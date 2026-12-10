#!/usr/bin/env python3
"""Replay public worker submissions through the actual UniLab campaign engine."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.query_knowledge_base import retrieve
from unilab.campaign import CampaignConfig, CampaignRunner, CampaignRunStatus
from unilab.execution import WorkerExecutionMode
from unilab.lkb import evidence_refs_from_expansion
from unilab.schema import ArtifactType, ProvenanceLabel, Verdict
from unilab.templates import build_artifact_template

PROPOSITION = 'prop-axiom-t'
EXAMPLE = Path(__file__).resolve().parent
KB = ROOT / 'examples' / 'knowledge-base'


def finite_search():
    """Exhaustively check the correspondence on frames of size one, two and three."""
    results = []
    for size in (1, 2, 3):
        frames = 1 << (size * size)
        mismatches = 0
        for edges in range(frames):
            successors = [[v for v in range(size) if edges & (1 << (w * size + v))] for w in range(size)]
            reflexive = all(w in successors[w] for w in range(size))
            valid = True
            for valuation in range(1 << size):
                for w in range(size):
                    box_p = all(valuation & (1 << v) for v in successors[w])
                    if box_p and not valuation & (1 << w):
                        valid = False
            mismatches += valid != reflexive
        results.append({'worlds': size, 'frames': frames, 'mismatches': mismatches})
    return results


class ExampleWorkers:
    """The known example supplies offline role responses. Scheduling stays in UniLab."""

    def __init__(self):
        self.material = json.loads((EXAMPLE / 'responses.json').read_text(encoding='utf-8'))
        self.definitions = {}
        self.finite_results = []

    def respond(self, request):
        role = request['worker_type']
        route = request['route_id']
        revision = route != 'route-campaign-primary'
        text = self.material
        if role == 'lkb_retrieval_dereference_worker':
            packet, expansion = retrieve(KB, text['query'], claim_id=PROPOSITION)
            if expansion['unresolved_items']:
                raise RuntimeError('The public primer has an unresolved source pointer')
            refs = evidence_refs_from_expansion(claim_id=PROPOSITION, expansion=expansion)
            titles = {item['item_id']: item['title'] for item in packet['core_items']}
            output = []
            for ref in refs:
                if str(ref.kind) != 'lkb_statement' or not ref.dereferenced:
                    raise RuntimeError('Expected resolved statements for all three definitions')
                title = titles[ref.source_qualified_item_id]
                ref.evidence_id = 'evidence-' + title.lower().replace(' ', '-')
                self.definitions[title] = ref.evidence_id
                output.append(ref.artifact().to_dict())
            if set(self.definitions) != {'Box semantics', 'Reflexivity', 'Frame validity'}:
                raise RuntimeError('The proof requires all three definitions')
            return output
        if role == 'definition_assumption_auditor':
            return [self.objection('audit-scope', route, role, text['audit']['summary'], text['audit']['details'])]
        if role == 'counterexample_worker':
            self.finite_results = finite_search()
            if any(row['mismatches'] for row in self.finite_results):
                raise RuntimeError('The finite check found a counterexample to the correspondence')
            item = build_artifact_template(artifact_type='counterexample', route_id=route,
                target_claim_id=PROPOSITION, artifact_id='finite-search', author=role)
            checked = sum(row['frames'] for row in self.finite_results)
            item['payload'].update(status='failed', search_strategy=['Enumerate all relations on up to three labeled worlds and all truth assignments for p.'],
                failed_attempts=[f'No counterexample to the equivalence among {checked} frames.'],
                suggested_repairs=['Construct a general countervaluation on a frame missing a self-loop.'],
                provenance_label='original reasoning')
            return [item]
        if role == 'proof_worker':
            item = build_artifact_template(artifact_type='proof_attempt', route_id=route, target_claim_id=PROPOSITION,
                artifact_id='proof-repaired' if revision else 'proof-forward', author=role)
            content = [text['forward'], *(text['reverse'] if revision else [])]
            item['payload'].update(status='complete' if revision else 'partial', evidence_refs=list(self.definitions.values()),
                proof_steps=[{'step_id': f'step-{i}', 'claim': step['claim'], 'justification': step['justification'],
                              'evidence_refs': [self.definitions[t] for t in step['definitions']],
                              'provenance_label': 'original reasoning'} for i, step in enumerate(content, 1)],
                required_lemmas=[], failure_diagnostics=[] if revision else [text['gap']], provenance_label='original reasoning')
            return [item]
        if role == 'skeptic_worker':
            if revision:
                return [self.objection('check-repair', 'proof-repaired', role, 'The countervaluation is admissible.',
                                       [text['recheck']], severity='minor')]
            return [self.objection('objection-converse', 'proof-forward', role, text['gap'],
                ['The draft starts with a reflexive frame. It offers no argument from validity back to reflexivity.'])]
        if role == 'referee':
            adapted = Verdict(referee='referee', target_type='route', target_id=route,
                status='proved' if revision else 'inconclusive', rationale=text['accepted'] if revision else text['review'],
                final_label=ProvenanceLabel.ORIGINAL_REASONING if revision else ProvenanceLabel.CONJECTURAL,
                blocking_issues=[] if revision else [text['gap']], required_next_tasks=[] if revision else text['actions'],
                accepted_evidence_refs=list(self.definitions.values()), verdict_id='verdict-accepted' if revision else 'verdict-open')
            return [adapted.artifact().to_dict()]
        raise ValueError(f'No example response for {role}')

    @staticmethod
    def objection(artifact_id, target, role, summary, details, severity='needs_review'):
        item = build_artifact_template(artifact_type=ArtifactType.OBJECTION, artifact_id=artifact_id,
            target_type='proof_attempt' if target.startswith('proof-') else 'route', target_id=target, author=role)
        item['payload'].update(summary=summary, severity=severity, details=details, provenance_label='original reasoning')
        return item


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def run(out_dir):
    workers = ExampleWorkers()
    config = CampaignConfig(out_dir=out_dir, lkb_root=KB, proposition_id=PROPOSITION,
        proposition_title='Axiom T characterizes reflexivity', proposition_text=workers.material['statement'],
        proposition_domain='modal logic', proposition_assumptions=[workers.material['scope']],
        worker_execution_mode=WorkerExecutionMode.HANDOFF, max_rounds=3, max_tasks=12)
    runner = CampaignRunner(config)
    result = runner.run()
    ticks = []
    resumed = False
    while result['run_status'] == CampaignRunStatus.AWAITING_WORKER_OUTPUT:
        task_id = result['awaiting_task_id']
        request = read_json(out_dir / 'spawn-requests' / f'{task_id}.json')
        task = read_json(out_dir / 'artifacts' / f'{task_id}.json')['payload']
        outputs = workers.respond(request)
        path = Path(request['expected_output_path'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(outputs, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        result = runner.collect(continue_after_collect=False)
        ticks.append({'task': task_id, 'role': request['worker_type'], 'graph': task['task_graph_id'],
                      'route': task['route_id'], 'depends_on': task['depends_on'], 'inputs': request['resolved_input_refs'],
                      'outputs': [artifact['artifact_id'] for artifact in outputs]})
        if result['run_status'] == CampaignRunStatus.TERMINAL:
            break
        if outputs[0]['artifact_id'] == 'verdict-open':
            # Discard the current runner, then reconstruct campaign state from its files and ledger.
            runner = CampaignRunner(config)
            state = runner.resume()
            resumed = state.route_id != 'route-campaign-primary' and state.task_count == len(ticks)
            result = runner.run_until_stop(state)
        else:
            result = runner.step()
    if not resumed or result['outcome'] != 'proved' or result['run_status'] != CampaignRunStatus.TERMINAL:
        raise RuntimeError(f'Unexpected campaign result: {result["outcome"]}')
    ledger = read_json(out_dir / 'ledger.json')['artifacts']
    graphs = [item['artifact_id'] for item in ledger if item['artifact_type'] == 'task_graph']
    verdicts = [{key: item['payload'][key] for key in ('verdict_id', 'status', 'rationale', 'required_next_tasks')}
                for item in ledger if item['artifact_type'] == 'verdict']
    routes = read_json(out_dir / 'projections/routes.json')['routes']
    sources = [{key: item['payload'][key] for key in ('evidence_id', 'source_qualified_item_id', 'kind', 'dereferenced')}
               for item in ledger if item['artifact_type'] == 'evidence']
    return {'statement': workers.material['statement'], 'mode': 'Offline example using recorded role responses',
            'scope': 'UniLab ran scheduling, validation, replanning, state recovery and reporting. The example executed local retrieval and finite enumeration. The proof and review text were prepared for this demonstration.',
            'ticks': ticks, 'graphs': graphs, 'routes': [{'id': row['route_id'], 'status': row['status']} for row in routes],
            'resumed_after': 'verdict-open', 'finite_check': workers.finite_results, 'sources': sources, 'verdicts': verdicts,
            'outcome': result['outcome'], 'rounds': result['round_count'], 'ledger_artifacts': len(ledger)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help='An empty directory for run artifacts (defaults to a fresh temp directory).')
    parser.add_argument('--record', type=Path, help='Write a portable, metadata-only run digest with the public verdicts.')
    args = parser.parse_args()
    out = args.out.resolve() if args.out else Path(tempfile.mkdtemp(prefix='unilab-axiom-t-'))
    record = run(out)
    if args.record:
        args.record.write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    for index, tick in enumerate(record['ticks'], 1):
        print(f'{index:2}. {tick["role"]} → {", ".join(tick["outputs"])}')
    print(f'\nOutcome: {record["outcome"]} (informal proof, reviewed).')
    print(f'Read the local campaign report: {out / "campaign-report.md"}')


if __name__ == '__main__':
    main()

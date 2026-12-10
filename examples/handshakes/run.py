#!/usr/bin/env python3
"""Replay public worker submissions through the actual UniLab campaign engine."""

from __future__ import annotations

import argparse
import json
from itertools import combinations
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.query_knowledge_base import retrieve
from unilab.campaign import CampaignConfig, CampaignRunner, CampaignRunStatus
from unilab.execution import WorkerExecutionMode
from unilab.lkb import evidence_refs_from_expansion
from unilab.schema import ArtifactType, EvidenceKind, EvidenceRef, ProvenanceLabel, Verdict
from unilab.templates import build_artifact_template

PROPOSITION = 'prop-handshake-parity'
EXAMPLE = Path(__file__).resolve().parent
KB = ROOT / 'examples' / 'knowledge-base'


def finite_search():
    """Check every labeled simple graph on one to five guests and find a failed pairing."""
    guests = ('Cy', 'Ada', 'Bo', 'Di', 'Eli')
    results = []
    witness = None
    for size in range(1, len(guests) + 1):
        pairs = list(combinations(guests[:size], 2))
        patterns = 1 << len(pairs)
        violations = 0
        for mask in range(patterns):
            handshakes = [pair for index, pair in enumerate(pairs) if mask & (1 << index)]
            tallies = dict.fromkeys(guests[:size], 0)
            for left, right in handshakes:
                tallies[left] += 1
                tallies[right] += 1
            odd_guests = [guest for guest, count in tallies.items() if count % 2]
            violations += len(odd_guests) % 2
            # With just two odd guests there is only one possible partner pairing.
            if witness is None and len(odd_guests) == 2 and tuple(odd_guests) not in handshakes:
                witness = {'handshakes': [sorted(pair) for pair in handshakes],
                           'tallies': dict(sorted(tallies.items())), 'odd_guests': sorted(odd_guests)}
        results.append({'guests': size, 'handshake_patterns': patterns, 'parity_violations': violations})
    return results, witness


class ExampleWorkers:
    """The known example supplies offline role responses. Scheduling stays in UniLab."""

    def __init__(self):
        self.material = json.loads((EXAMPLE / 'responses.json').read_text(encoding='utf-8'))
        self.definitions = {}
        self.finite_results = []
        self.pairing_witness = None

    def respond(self, request):
        role = request['worker_type']
        route = request['route_id']
        revision = route != 'route-campaign-primary'
        text = self.material
        if role == 'lkb_retrieval_dereference_worker':
            packet, expansion = retrieve(KB, text['query'], claim_id=PROPOSITION, run_id='handshakes')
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
            if set(self.definitions) != {'Personal tally', 'Counting both ends', 'Odd and even totals'}:
                raise RuntimeError('The proof requires all three definitions')
            return output
        if role == 'definition_assumption_auditor':
            return [self.objection('audit-scope', route, role, text['audit']['summary'], text['audit']['details'])]
        if role == 'counterexample_worker':
            self.finite_results, self.pairing_witness = finite_search()
            if any(row['parity_violations'] for row in self.finite_results) or self.pairing_witness is None:
                raise RuntimeError('The finite check did not confirm the sample or find its pairing witness')
            checked = sum(row['handshake_patterns'] for row in self.finite_results)
            witness = self.pairing_witness
            evidence = EvidenceRef(kind=EvidenceKind.EXECUTABLE_RESULT, claim_id=PROPOSITION,
                supports=f'Checked {checked} simple handshake patterns on one to five guests. All had an even number of odd tallies.',
                provenance_label=ProvenanceLabel.ORIGINAL_REASONING, evidence_id='finite-enumeration').artifact().to_dict()
            evidence['payload']['pairing_witness'] = witness
            item = build_artifact_template(artifact_type='counterexample', route_id=route,
                target_claim_id='claim-partner-pairing', artifact_id='pairing-counterexample', author=role)
            item['payload'].update(status='verified', search_strategy=['Test all subsets of the possible pairs of guests.'],
                construction_handle=', '.join(f'{a} and {b}' for a, b in witness['handshakes']),
                violates_claim='Guests with odd tallies can always pair off as actual handshake partners.',
                verification_refs=['finite-enumeration'], failed_attempts=[f'No violation of the parity theorem in {checked} patterns.'],
                suggested_repairs=['Count both ends of all events, then use parity.'], provenance_label='original reasoning')
            return [evidence, item]
        if role == 'proof_worker':
            item = build_artifact_template(artifact_type='proof_attempt', route_id=route, target_claim_id=PROPOSITION,
                artifact_id='proof-repaired' if revision else 'proof-pairing', author=role)
            content = text['repair'] if revision else text['first_draft']
            item['payload'].update(status='complete' if revision else 'partial', evidence_refs=list(self.definitions.values()),
                proof_steps=[{'step_id': f'step-{i}', 'claim': step['claim'], 'justification': step['justification'],
                              'evidence_refs': [self.definitions[t] for t in step['definitions']],
                              'provenance_label': step.get('provenance', 'original reasoning')} for i, step in enumerate(content, 1)],
                required_lemmas=[], failure_diagnostics=[] if revision else [text['gap']], provenance_label='original reasoning')
            return [item]
        if role == 'skeptic_worker':
            if revision:
                return [self.objection('check-repair', 'proof-repaired', role, 'The total-count proof covers repeats and zero tallies.',
                                       [text['recheck']], severity='minor')]
            return [self.objection('objection-pairing', 'proof-pairing', role, text['gap'],
                [text['objection']])]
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
        proposition_title=workers.material['question'], proposition_text=workers.material['statement'],
        proposition_domain='elementary combinatorics', proposition_assumptions=[workers.material['scope']],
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
               for item in ledger if item['artifact_type'] == 'evidence' and item['payload']['kind'] == 'lkb_statement']
    return {'question': workers.material['question'], 'statement': workers.material['statement'], 'mode': 'Offline example using recorded role responses',
            'scope': 'UniLab ran scheduling, validation, replanning, state recovery and reporting. The example executed local retrieval and finite enumeration. The proof and review text were prepared for this demonstration.',
            'ticks': ticks, 'graphs': graphs, 'routes': [{'id': row['route_id'], 'status': row['status']} for row in routes],
            'resumed_after': 'verdict-open',
            'enumeration_scope': 'One to five labeled guests, at most one handshake per pair. For each pattern, count the odd tallies. To find a counterexample to the proposed partner pairing, look for exactly two odd-tally guests who did not shake each other’s hands.',
            'finite_check': workers.finite_results,
            'pairing_witness': workers.pairing_witness, 'sources': sources, 'verdicts': verdicts,
            'outcome': result['outcome'], 'rounds': result['round_count'], 'ledger_artifacts': len(ledger)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help='An empty directory for run artifacts (defaults to a fresh temp directory).')
    parser.add_argument('--record', type=Path, help='Write a portable, metadata-only run digest with the public verdicts.')
    args = parser.parse_args()
    out = args.out.resolve() if args.out else Path(tempfile.mkdtemp(prefix='unilab-handshakes-'))
    record = run(out)
    if args.record:
        args.record.write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    for index, tick in enumerate(record['ticks'], 1):
        print(f'{index:2}. {tick["role"]} → {", ".join(tick["outputs"])}')
    print(f'\nOutcome: {record["outcome"]} (informal proof, reviewed).')
    print(f'Read the local campaign report: {out / "campaign-report.md"}')


if __name__ == '__main__':
    main()

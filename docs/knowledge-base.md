# Bring your own knowledge base

The proof workflow takes a local **context pack** containing searchable metadata. An item can point to the exact lines supporting a definition, theorem or proof. Your existing catalog can generate this JSON, or you can write a small pack by hand. The example uses a one-page note about guests counting handshakes and runs with Python and the modules in this repository.

## Try the included pack

Run these commands from the repository root.

```sh
python3 tools/query_knowledge_base.py check --kb examples/knowledge-base
python3 tools/query_knowledge_base.py query --kb examples/knowledge-base \
  "How can counting a handshake at both ends explain why an even number of guests have an odd tally?" \
  --claim prop-handshake-parity --limit 3 --show-excerpts
```

The check reports four cards. The query retrieves **Counting both ends**, **Odd and even totals** and **Personal tally** in that order. Open lines 6–7 of the source for `handshake-primer:card-00002` to see why each handshake adds two marks to the guests' combined tally. A fourth card about seating order falls outside the three-item budget. Removing `--show-excerpts` keeps the passages out of the command output.

The note and its four cards were written for this example. Each card names its source and gives an inclusive range in that file. The complete input is the [context pack](../examples/knowledge-base/context-pack.json) and its [line-indexed source](../examples/knowledge-base/references/tex-source/counting/handshake-primer/cleaned/body.tex).

## Connect a different source

1. Pick a stable source key such as `my-primer`. Export the relevant text of a source you can use into `references/tex-source/<field>/my-primer/cleaned/body.tex` under your chosen KB directory. This file may contain UTF-8 plain text, Markdown or TeX. The resolver reads it as lines. It does not compile it.
2. Count the lines in that exported file, starting at **1**. Give each definition, lemma or theorem its own item ID and the inclusive range covering its statement. If it has a proof, save the proof range on the same record.
3. Write those records to `context-pack.json` in the KB directory. Run the same `check` and `query` commands with `--kb /path/to/your-kb`. To use another pack filename, also supply `--pack your-pack.json`. Both commands read local files. They require no model, API key, search service or network connection.

For example, the following three-line body contains a definition, a lemma and its proof.

```text
A pair of socks consists of two socks.
Three complete pairs contain an even number of socks.
Counting the socks in the three pairs gives two plus two plus two, which is six.
```

Place it in `references/tex-source/counting/my-primer/cleaned/body.tex`. A minimal working pack for the lemma is

```json
{
  "primary_cards": [
    {
      "item_id": "my-primer:three-pairs",
      "source_key": "my-primer",
      "title": "Counting socks in three pairs",
      "card_type": "lemma",
      "statement_range": { "line_start": 2, "line_end": 2 },
      "proof": { "proof_pointer": "my-primer:lines 3-3" }
    }
  ]
}
```

For this example, query `"counting socks in pairs"`. The result includes a statement reference and a proof reference, both attached to your claim. The proof pointer is source-qualified so the nested proof resolves independently.

## Field contract

| Purpose | Field and behavior |
| --- | --- |
| Pack | Use one JSON object. A `.jsonl` extension also expects a single JSON object in this adapter. Choose a recognized array such as `primary_cards`, `supporting_cards` or `background_definitions`. A single array suffices. |
| Item identity | Each record needs a unique identifier. The parser accepts `item_id`, `card_id` or `id`. Using `<source-key>:<local-id>` avoids collisions when combining sources. |
| Titles and types | `title` and `card_type` make items easy to find and identify. The parser can fall back to the ID as a title and `unknown` as a type. |
| Source lookup | For the layout above, supply `source_key` for a structured statement range, or give a source-qualified pointer such as `"my-primer:lines 2-2"` in `statement_pointer`. Keep source keys distinct. |
| Statement | `statement_range` takes integer `line_start` and `line_end`. The string pointer is an alternative. A card without a range or pointer can serve as retrieval context. |
| Proof | Optional. A source-qualified `proof.proof_pointer` is sufficient. The adapter also reads `proof.proof_range`; for a nested numeric range, put `source_key` on the enclosing `proof` object or ensure the statement supplies the same source. Keep a linked proof in the same source as its statement. |
| Ranking | Optional `keywords`, `retrieval_text`, `statement_summary`, `dependency_role`, `source_title` and `citekey` feed the weighted lexical ranker. Compact packets keep the highest-ranked items within the requested budget. |
| Citation and review | Use a real `citekey` and an accurate `source_title` when available. `verification.status`, `checked_against_source` and `needs_manual_verification` can preserve upstream checks. A successful range lookup only confirms the cited passage is present. |

Use the **cleaned body's line numbers**. PDF pagination and printed theorem or definition numbers can be retained as citation metadata. They are separate from the resolver's line coordinates. If you edit a source body, update its pointers and run `check` again.

## Start a campaign with your KB

The general campaign runner accepts a proposition and a KB directory. This example starts a fresh local campaign with the bundled pack. Set `kb_dir` to your own KB to use your sources.

```sh
kb_dir=examples/knowledge-base
campaign_dir=$(mktemp -d "${TMPDIR:-/tmp}/unilab-kb.XXXXXX")
python3 scripts/unilab_run_research_campaign.py --start \
  --proposition "At a finite party, an even number of guests shook hands an odd number of times." \
  --domain counting --lkb-root "$kb_dir" \
  --worker-execution-mode handoff --out "$campaign_dir"
```

In handoff mode the controller queues a retrieval task, writes instructions for the assigned worker and pauses at `awaiting_worker_output`. The output names the next worker, `lkb_retrieval_dereference_worker`. Inside the campaign directory, `handoffs/task-campaign-lkb.json` identifies the instructions and the expected worker-output file. After the worker writes its artifact there, collect it with

```sh
python3 scripts/unilab_run_research_campaign.py --resume "$campaign_dir" \
  --collect --lkb-root "$kb_dir" --worker-execution-mode handoff
```

## Hand the result to a proof worker

The Python API returns the ranked packet and its expansion. This example reads actual local passages before creating evidence references.

```python
from pathlib import Path

from tools.query_knowledge_base import retrieve
from unilab.lkb import evidence_refs_from_expansion

packet, expansion = retrieve(
    Path("examples/knowledge-base"), "personal tally and counting both ends",
    limit=2, claim_id="sum-of-tallies", run_id="my-proof",
)
if expansion["unresolved_items"]:
    raise ValueError(expansion["unresolved_items"])
refs = evidence_refs_from_expansion(claim_id="sum-of-tallies", expansion=expansion)
for ref in refs:
    print(ref.kind, ref.source_qualified_item_id, ref.provenance_label)
```

The packet carries item IDs, titles and pointers. The expansion carries the source lines that were actually read. The workflow can put the resulting evidence IDs on a proof step and store the reference without copying the source text into its ledger. `LKB-supported` records this connection to the text. Mathematical review and formal verification are separate steps. Read the [runnable handshake example](../examples/handshakes/run.py) for the handoff into the worker graph.

`check` returns a nonzero exit code for duplicate IDs, missing bodies or invalid ranges. It lists pointerless cards under `metadata_only`. The query caps each item's combined statement and proof excerpts at 4,000 characters and marks any truncated excerpt. Full-text ingestion, PDF conversion, embeddings and source discovery can be handled upstream. The pack and its line-indexed sources are the integration boundary.

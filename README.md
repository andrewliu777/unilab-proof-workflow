# UniLab · AI Proof Assistant for Mathematical Logic

UniLab coordinates agents that look up facts, try a proof, look for counterexamples, and decide whether the argument holds. Here is a question you can use to follow one whole run.

## Could exactly three guests raise their hands?

At the end of a party, the host asks, “Raise your hand if you shook hands an odd number of times tonight.” Exactly three hands go up. **Could everyone have counted correctly?** Count only handshakes between guests.

The answer is **no**. The first proof gets that answer for the wrong reason: it claims the guests with odd counts can pair up with someone they shook hands with. Try just two handshakes: Ada shakes Cy’s hand, then Bo shakes Cy’s hand. Ada and Bo each count one, yet they never shook hands with each other.

The skeptic challenges that pairing. The referee sends the proof back, and the repair counts *marks*: each handshake adds one beside each of two names. Cross out marks in pairs beside each name. The total left is still even, with exactly one mark per guest who raised a hand.

**[Follow the handshake case, from first draft to referee verdict](docs/handshakes.md)** · **[Connect your own knowledge base](docs/knowledge-base.md)** · **[Inspect the orchestration code](unilab/campaign.py)**

The proof and review text are prepared for this offline example. When you run it, the Academic Production engine actually retrieves three passages from the sample Logic Knowledge Base, checks small parties, schedules the nine worker handoffs, and resumes the repaired proof from its ledger.

## How a campaign works

```mermaid
flowchart TD
    Q[Proposition and assumptions] --> G[Route and task graph]
    G --> R[Retrieve definitions]
    K[(Local knowledge base)] --> R
    G --> A[Audit assumptions]
    R --> P[Draft a proof]
    A --> P
    A --> C[Search for counterexamples]
    P --> S[Challenge the draft]
    P --> J[Referee]
    S --> J
    C --> J
    J -->|Specific gap| F[Plan follow-up tasks]
    F -->|Prior work and objections| P
    J -->|Decision| O[Proof, refutation or blocker report]
```

A route is a proposed way to settle the proposition. Its task graph records dependencies. The controller dispatches a ready task with its role instructions, assigned inputs and the accepted outputs of its dependencies. The worker returns a typed artifact. Before appending it, the controller checks that the scheduled role can produce that artifact and that its evidence labels satisfy the contract. [Controller](unilab/controller.py) · [Worker contracts](unilab/contracts.py)

A referee verdict can request another proof attempt, a definition audit, a search for a counterexample, more evidence or a change of route. The planner turns those actions into a bounded follow-up graph. Later workers receive a digest of previous attempts and blockers. The append-only ledger keeps the original draft and the objection that led to its repair. The runner can also stop for a human decision or when it reaches the configured budget. [Strategy planner](unilab/strategy.py) · [Ledger projections](unilab/projections.py)

An optional literature worker can suggest papers worth checking. It passes bibliographic leads to the other workers. To cite a passage as knowledge-base evidence, a worker must resolve it back to its source. [Literature worker](unilab/literature.py) · [Evidence adapter](unilab/lkb.py)

## Bring your own knowledge base

The engine reads a local context pack and follows source pointers for the entries it selects. A search hit supplies context. Resolving a statement or proof pointer supplies evidence that can be cited by ID. The bundled miniature library contains original teaching material with source-qualified IDs and line ranges, so you can inspect both sides of that interface. [Format and validation commands](docs/knowledge-base.md) · [Example library](examples/knowledge-base)

To see exactly what a worker can retrieve, try the sample library below. Replace `examples/knowledge-base` with the directory holding your own pack and sources to run the same check locally.

```sh
python3 tools/query_knowledge_base.py check --kb examples/knowledge-base
python3 tools/query_knowledge_base.py query --kb examples/knowledge-base "How can counting a handshake at both ends explain why an even number of guests have an odd tally?" --show-excerpts
```

## Try the workflow locally

The worked example needs Python 3.11 or later. Run these commands from the repository root.

```sh
python3 examples/handshakes/run.py --out runs/handshakes
python3 -m unittest discover -s tests
```

For another proposition, use the [campaign CLI](scripts/unilab_run_research_campaign.py). In handoff mode it pauses with instructions for the next worker. Its optional Codex CLI executor launches bounded model-backed workers using your configured Codex installation. The local fallback exercises the orchestration without model calls. Each run writes its own ledger, task queue and campaign report. [Worker execution modes](unilab/execution.py)

## Contributors

- [andrewliu777](https://github.com/andrewliu777) — project owner and designer of the proof workflow.
- [OpenAI Codex](https://github.com/codex) — implementation assistance, the public handshake example, and regression testing.

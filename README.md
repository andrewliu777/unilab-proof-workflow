# UniLab · AI Proof Assistant for Mathematical Logic

UniLab coordinates agents working on a mathematical proposition. A proof worker drafts an argument, a counterexample worker searches for a way to break it, and a skeptic checks which steps the evidence supports. A referee can send the work back with a specific obligation. The controller then schedules the repair and delivers the earlier artifacts to the workers who need them.

**[Read a complete proof campaign](docs/axiom-t.md)** · **[Connect your own knowledge base](docs/knowledge-base.md)** · **[Inspect the orchestration code](unilab/campaign.py)**

This repository contains the orchestration engine from **Academic Production** and the adapter it uses to read a **Logic Knowledge Base**. A four-card public library is included. You can point the same adapter at your own sources.

## One case you can follow on GitHub

When does “necessarily true” imply “true here”? In a Kripke frame, the formula **□p → p** is valid exactly when every world can see itself. The first draft explains why a self-loop suffices. The referee still needs to know what happens on *every* frame missing a self-loop. The repair chooses a world without one and makes *p* false only there.

The [worked example](docs/axiom-t.md) follows this objection through nine worker handoffs over two rounds. Its proof and review text are prepared public submissions. Running it executes the scheduler, resolves three definition pointers, checks all 530 frames with up to three labeled worlds, then resumes from the ledger to process the repair. The result is a reviewed natural-language proof.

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
python3 tools/query_knowledge_base.py query --kb examples/knowledge-base "box semantics, frame validity and reflexivity" --show-excerpts
```

## Try the workflow locally

The worked example needs Python 3.11 or later. Run these commands from the repository root.

```sh
python3 examples/axiom_t/run.py --out runs/axiom-t
python3 -m unittest discover -s tests
```

For another proposition, use the [campaign CLI](scripts/unilab_run_research_campaign.py). In handoff mode it pauses with instructions for the next worker. Its optional Codex CLI executor launches bounded model-backed workers using your configured Codex installation. The local fallback exercises the orchestration without model calls. Each run writes its own ledger, task queue and campaign report. [Worker execution modes](unilab/execution.py)

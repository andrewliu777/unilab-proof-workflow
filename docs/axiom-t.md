# A proof campaign, from claim to verdict

**Claim.** A frame validates □p → p exactly when its accessibility relation is reflexive.

Imagine each world as a point and each accessible world as the end of an outgoing arrow. At a world *w*, □p means that *p* is true at every world that *w* can see. The question is whether *w* itself must then satisfy *p*.

[Read the recorded handoffs](../examples/axiom_t/record.json) · [Read the worker submissions](../examples/axiom_t/responses.json) · [Inspect the runnable case](../examples/axiom_t/run.py)

## What happened in the run

| Handoff | What changed |
| --- | --- |
| Retrieval worker → proof worker | The worker resolved three definitions against the source text. The proof received their evidence IDs. |
| Definition auditor → counterexample and proof workers | The audit fixed the scope of the quantifiers. Frame validity covers every world and every valuation on the frame. |
| Counterexample worker → referee | An exhaustive search checked every relation and valuation on one, two and three labeled worlds. None of the 530 frames contradicted the correspondence. The general case remained open. |
| Proof worker → skeptic → referee | The skeptic challenged the missing converse in `proof-forward`. The referee accepted the forward direction and recorded `verdict-open` with three actions: revise the route, repair the proof and repeat the skeptic's review. |
| Planner → controller | The planner superseded the first route and created a follow-up task graph. A fresh runner resumed from the persisted ledger and dispatched the repair with the earlier draft and objection. |
| Proof worker → skeptic → referee | The skeptic checked the new valuation, including a world with no successors. The referee recorded `verdict-accepted`. Both verdicts and both drafts are traceable in the same ledger. |

These are nine worker handoffs across two rounds. The run record lists each task's dependencies, the inputs it actually received, and the IDs it produced. The six roles can be inspected independently in the [worker instructions](../.agents/skills).

## What the proof needs from the library

The source is an original four-definition primer. Three definitions matter here. **Box semantics** explains what □p means at one world. **Frame validity** requires truth at every world under every valuation. **Reflexivity** means that every world can see itself. The fourth definition, transitivity, concerns two consecutive arrows and plays no role in the argument.

The retrieval worker opens the selected ranges in the source and passes source-qualified evidence references downstream. You can compare the card for box semantics with lines 2–4 of the actual file. [Context pack](../examples/knowledge-base/context-pack.json) · [Original source](../examples/knowledge-base/references/tex-source/general-logic/modal-primer/cleaned/body.tex#L2-L4)

## The gap in the first draft

Suppose the frame is reflexive. Pick any valuation and any world *w* where □p holds. Every successor of *w* satisfies *p*. Reflexivity makes *w* one of those successors, so *p* holds at *w*. This proves □p → p everywhere under every valuation on that frame.

The draft establishes that reflexivity **suffices**. The target also says it is **necessary**. Drawing a single frame on which □p → p fails would illustrate the problem. A proof must supply a countervaluation on *each* frame that lacks reflexivity.

## The repair

Pick any non-reflexive frame and choose a world *w* without a self-loop. Make *p* false at *w* and true everywhere else. Every successor of *w* differs from *w*, so □p is true there. This includes the case where *w* has no successors at all. But *p* is false at *w*. That valuation falsifies □p → p at *w*, so the frame fails to validate it.

Together the first draft and the repair prove both directions. The referee's final verdict concerns this natural-language argument. The source definitions establish the semantics. The choice of a valuation is a new reasoning step.

The equivalence is a standard modal correspondence. For a published statement, see Fact 5.1 in [Krogmeier et al., *Synthesizing Axiomatizations using Logic Learning*](https://madhu.cs.illinois.edu/oopsla-axiomsynthesis.pdf#page=14).

## Reproduce the handoffs

The bundled workers use prepared submissions so that readers can reproduce the same gap and repair without model credentials. The campaign runner, controller, retrieval, dependency resolution and verdict processing execute locally. Run the example from the repository root and read the generated `campaign-report.md` alongside `ledger.json`.

```sh
python3 examples/axiom_t/run.py --out runs/axiom-t
```

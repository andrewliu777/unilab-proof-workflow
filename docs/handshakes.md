# The handshake puzzle

The host asks, “Who shook hands an odd number of times at tonight’s party?” Exactly three guests raise their hands. Could everyone have counted correctly?

**No.** The number of raised hands must be even. Everyone counts handshakes with other guests, and a guest who shook no hands counts zero. Here is how UniLab gets from a plausible first answer to an argument that works for any finite party.

## Where the first draft goes wrong

The proof worker tries to pair each guest who raised a hand with another such guest they shook hands with. If those pairs existed, there would indeed be an even number of raised hands. But try this party:

| Guest | Whose hand did they shake? | Count | Raise a hand? |
| --- | --- | ---: | --- |
| Ada | Cy | 1 | Yes |
| Bo | Cy | 1 | Yes |
| Cy | Ada and Bo | 2 | No |

Ada and Bo are the only two with raised hands. They never shook hands with each other. The party gives the right answer—two hands went up—but breaks the draft’s pairing rule. The referee asks for a reason that works even at a party like this one.

## The repair you can do on paper

1. **Keep a tally beside each name.** When two people shake hands, add one mark beside each person. After any number of handshakes the total number of marks is even, because they arrived two at a time.
2. **Cross out pairs beside each name.** Removing two marks at a time keeps the total even. A guest with an even tally has no marks left. A guest with an odd tally has exactly one.
3. **Count the marks left.** Each remaining mark stands for one raised hand. Since the number of marks left is even, the number of raised hands is even too. It cannot be three.

This works for any finite number of guests and still works if two guests shake hands more than once. For Ada, Bo and Cy, the tallies start at 1, 1 and 2. Cross out Cy’s two marks and the two raised hands are accounted for.

## Inside this run

| Who acted | What the next worker could use |
| --- | --- |
| Retrieval worker | Opened three passages from the public notes: **Personal tally**, **Counting both ends**, and **Odd and even totals**. Each carries its source ID and line range. |
| Definition auditor | Set the counting rule: a handshake has two different participants in the group. Each participant counts that event once. |
| Counterexample worker | Checked all 1,099 possible patterns among one to five labeled guests when each pair shakes at most once. Found a three-person objection to the draft’s pairing rule. The finite check alone cannot settle every party size. |
| Proof worker, skeptic, then referee | The first draft proposed the pairing. The skeptic identified the unsupported step, and the referee left the verdict open and requested a repair and a fresh review. |
| Planner and controller | Created a follow-up task graph. A fresh runner resumed from the saved ledger and passed the earlier work to the repair worker. |
| Proof worker, skeptic, then referee | The revised draft counted tally marks. After a second review the referee accepted the natural-language proof. |

[Inspect the nine recorded handoffs](../examples/handshakes/record.json) · [Read the prepared worker responses](../examples/handshakes/responses.json) · [Open the source notes](../examples/knowledge-base/references/tex-source/counting/handshake-primer/cleaned/body.tex)

## Reproduce the run

The worker prose is prepared so you can reproduce the same reasoning error and repair without a model account. The scheduler, retrieval, counterexample search, validation and resume steps run locally. This command writes the full campaign report and proof ledger under `runs/handshakes/`.

```sh
python3 examples/handshakes/run.py --out runs/handshakes
```

# Rehearse the 30-minute walkthrough

Start with `python demo.py`. Pick one event and predict the next call before reading the rest.

## First five minutes

Explain the business problem in your own words. Revenue declined much more than traffic. Conversion fell. Two changes in history line up with lost revenue. A low-stock warning is a future risk. The already open replenishment makes a second order risky.

## Follow a single action through the code

1. Open analyze in my_agent/analysis.py. Why sum orders and views first? Averaging daily percentages weights a quiet day as much as a busy one.
2. Follow diagnose into select in my_agent/planner.py. Where does $99 come from? The audit event's old_value. The planner chooses an ID. Even a fabricated number in model text cannot become a tool argument.
3. Put a breakpoint at price_policy in my_agent/tools.py. Compute (139 − 99) / 139. Now try an edit to $97. The lower permitted bound is $97.30. Explain why Decimal matters at that boundary.
4. In my_agent/app.py compare validate_batch and review. An invalid edit prevents execution of the batch. After execution begins, the external store cannot participate in a SQLite transaction. An earlier verified change can survive a later failure.
5. Follow Tools.execute. A repeated price assignment is safe here after checking state. A repeated purchase may create two orders. Explain how you would reconcile a timeout after POST before considering another attempt.
6. Find finish. Show how the set of states distinguishes partial from success. Run `python -m pytest -q -k partial` and inspect the assertions.

## Practice live changes

- Lower the purchase cap to $4,000. First add tests for 142 and 143 units at $28. Change MAX_ORDER_USD in my_agent/analysis.py and check its import in my_agent/tools.py. Check that planning and enforcement agree. Update any expected demo quantities.
- Simulate a store that returns a different order quantity. Change only the test double's read response. Predict which comparison will fail and verify the trace retains the observed order.
- Explain the crash window after POST but before save. Sketch a durable intent row, an idempotency key shared with the upstream API, and a recovery worker that reads back before retrying.

## Questions worth answering honestly

**Why a single agent?** The workflow is short, the evidence is shared and every write needs the same policy. Separate analysis, selection and execution functions are easy to test independently.

**What can the model get wrong?** It can select irrelevant candidates or miss a request. Humans still review the proposals. A schema validates structure, while independent calculations establish the figures.

**Would you roll back everything?** These changes are independent. Undoing an order may be impossible and restoring a price might overwrite a newer decision. Report verified outcomes and require review for compensation.

**What did you test with a real model?** The automated suite exercises the adapter with stubbed responses. Describe live-provider results only after running them yourself.

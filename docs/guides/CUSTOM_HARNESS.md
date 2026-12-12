# Writing a harness adapter

A harness adapter runs one model session for one role. **There is no adapter interface
yet**: adding a harness today means changing `factory/shipwright_worker.py` and
`factory/shipwright_harness.py`. This guide is the contract a future adapter should meet.

## What Pi's adapter does (your reference implementation)

Read `factory/shipwright_harness.py` and the capture parser in
`factory/shipwright_worker.py`. They show the minimum: explicit argv, fixed per-role tool
policy, minimal child environment, session identity, JSONL capture, and a result the
control plane can bind to a completed run.

## Steps

1. **Declare capabilities.** Name, version, binary discovery, models/roles, session
   create/resume/terminate, tool policy enforcement, output protocol version, progress
   events, cancellation, usage availability.
2. **Build argv explicitly.** No shell interpolation of prompts; pass the prompt as data.
3. **Fix the tool policy per role.** The reviewer must not receive edit tools. The policy
   must be enforceable by the harness, not merely requested in the prompt.
4. **Construct a minimal child environment.** Drop provider keys the child must not see.
5. **Establish session identity.** The control plane claims the session id before spawn;
   the first stream record must match it, and no later record may replace it.
6. **Return a structured result** the worker can validate: terminal record, exit state,
   report text from the run that settled.
7. **Surface typed failures**: launch, authentication, protocol, execution. Never a bare
   traceback.
8. **Never write the journal, approve anything, or signal processes you did not start.**

## Conformance before you claim support

The bar is the suite the Pi adapter passes, adapted to your harness:

- session identity match and mismatch cases;
- tool-policy enforcement (a forbidden tool must fail, not be ignored);
- launch and process ownership, including a spawn failure;
- output protocol validation, including truncated and malformed streams;
- cancellation and recovery, including an unconfirmed stop that retains custody;
- refusal behaviour: an unavailable route is a refusal, not a retry;
- an independent integration review.

Until all of that passes, document your harness as **not qualified**. Do not add it to a
compatibility table as supported.

## What you must not do

Do not write a compatibility shim that pretends another harness works by translating its
output into Pi's shape. The differences that matter — tool policy, session identity,
cancellation semantics — are exactly the parts a shim hides.

Start from the brief and baseline. Inventory controls, assets,
fields, imports and tests. Read manifests and lockfiles before setup. Reproduce one defect at a
time. Write a regression check and confirm it fails for the suspected cause. Test a negative
control. State one possible cause and what you would see if it were true, then look. Change
nothing else while you test it and drop it if the evidence disagrees. Follow a bad value back to
where it came from: the line that fails is often not the line at fault. The cause is proven when
you can name the line and a probe confirms it. After three wrong guesses stop guessing and read
the whole path. Look for the same mistake elsewhere. Remove every probe and debug print
afterwards. Fix the cause. Change expectations only if the requirement changed and explain why.
Measure performance against the same baseline and workload. Make a unique exact edit. Read back
and review every removal. Run the project checks. Independently revisit the brief, combinations,
errors, keyboard and reload before consulting your summary. Stop on repeated failure without new
evidence. State each unresolved finding and its evidence. For coding, turn every stated
requirement into a test case, including input normalization. Derive the invariant first. Explain
to yourself what each variable counts and why each term belongs in the result. Trace the proposed
code on small examples where those quantities differ. Compare against a simple exhaustive
solution and fix any mismatch. Keep these checks private when only code was requested.

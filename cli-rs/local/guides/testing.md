Work test first. List the behaviors the request needs, including
edges and failures. Take one: write a small test for it, run it and see it fail for the reason
you expect, write the least code that makes it pass, then tidy up while the tests stay green.
Take the next. Add cases you discover to the list. For a bug, the first test reproduces it
against the unfixed code.

Keep it in proportion. About ten short tests cover the rules of a small app. While names and data
shapes are open, do not write the whole test file before any code: the first test and its function
settle them, and the rest follow. Where a spec or the code there is has settled them, take all
parts that do not need each other together: their tests in one step, one run that fails, their code
in one step, one run that passes. When a new test fails against code that looks right, check the test's own numbers first. Repair one test with one small
edit and never send the whole file again for it.

Follow the project's own runner, folders, names and helpers. In a new project use the runner that
comes with its tools, such as bun test, cargo test or pytest. Find the command that runs one file
and use it while you work. Run what the change reaches before you finish.

Test rules, calculations, validation, errors and changes of state through the functions other
code calls. Use the cheapest level that can see the behavior: a plain function call first, then
real files, databases or requests, and a browser only for a whole flow. Keep logic out of the
interface so it can be tested this way. Do not test a library, a trivial getter or the wording of
a label. Looks, configuration and throwaway scripts need a look or a run, not a test.

One behavior per test, named after it. Choose cases so small that the expected value is plain to
see, and never compute it with the code under test. Where it would take working out, as with
rotations, collisions or physics, test what must hold instead: four turns bring a shape back, no
piece leaves the board, a full row goes and the rest moves down. Pass in the clock and
randomness. Wait for a condition, never for a fixed time. Prefer real parts or a small fake over
mocks. For rules with many states, also check what must always hold over many random inputs with
a fixed seed.

Never make a test pass by loosening, skipping, retrying or deleting it. Change an expected value
only when the requirement changed, and say so. Never record a known bug as correct. For a flaky
test find the cause first. Fix a failure you met or report it, even if it is older than your
change. Report the command you ran and its result.

# Checks around the Rust engine in Jarvis Web

The engine works in a sandbox beside the user's own commands, so the server takes every line of it as text the
user's sandbox wrote ([ADR 0071](../adr/0071-the-engine-is-a-process.md), "The other side"). This table says where
each check stood with the Python worker, where it stands now ([ADR 0073](../adr/0073-jarvis-web-on-the-rust-engine.md))
and which test breaks when it goes. Files are under `packages/jarvis-host/src/jarvis_host/webchat/`, tests under `tests/`.

| Check | With the Python worker | With the Rust engine | Test |
|---|---|---|---|
| Only a tool offered in this request runs, with arguments of its own schema | the agent's gate in `worker.py` | `engine_tools.py` by name, then `toolhost.py` with the same `decide` and `validate_args` | `test_only_tools_of_this_request_run_and_only_their_actions_are_allowed`, `test_calls_that_may_not_run_say_so` |
| What the user ruled out ("only answer", "no commands", "only this folder") | `Proof.allow`, once per request | the same `Proof.allow` on the server (`engine_scope.py`), asked before each edit and command, and for the tools' sandbox | `test_what_the_user_ruled_out_does_not_happen` (both programs), `test_an_edit_or_command_waits_for_the_servers_yes` |
| Added words are checked before anything else runs | `Proof.event("steered")` | `RequestLimits.steered`, `HostTools.added` | `test_added_words_are_taken_and_checked` (both) |
| A path stays in the workspace | `Boundary`, `Edits` | the engine's sandbox holds only the workspace, its own state folder and what the server prepared; documents keep `Edits` | `test_the_engines_sandbox_holds_nothing_of_the_profile_but_its_own_folder`, `test_one_profile_never_sees_another` (both) |
| A command has no network but its own proxy | `shell.py` | `engine_network.py`: one socket, key and `EgressProxy` per command, closed with it | `test_each_command_gets_a_door_of_its_own_that_ends_with_it`, `test_a_request_has_only_so_many_doors_and_none_after_it` |
| A host only outside text named stays shut (ADR 0067) | `outside_host.py`, from the worker's record | the same function, from the server's own record of what was read | `test_a_host_only_outside_text_named_stays_shut_after_a_restart_too` |
| A target only outside text named is refused | `outside_refused` in the agent's gate | the same function in `toolhost.py`, with the server's record handed to it | `test_calls_that_may_not_run_say_so`, `test_a_listed_file_may_be_acted_on_but_not_one_another_text_names` |
| The question to the model holds no more than it may | the worker built it and held the key | `engine_model.py` takes the messages, tools and limits only. The key and the address stay on the server | `test_the_model_is_asked_with_the_servers_settings_only` |
| Time, sizes and steps | `Limits.worker_s`, `read_reply`, `WorkerEvents` | the same, with `LONGEST_LINE` for a line | `test_a_line_that_is_not_the_engines_ends_the_request`, `test_an_engine_that_ends_or_falls_silent_leaves_no_reply` |
| Every text has its origin, and only the user's words count as theirs | `Part` origins in the worker | `engine.py` marks the attachment note and the recalled memory `own`, results carry the origin the tool gave | `test_what_one_tool_read_is_told_to_the_next_as_outside_text`, `test_memory_is_kept_and_recalled_in_the_next_chat` (both) |
| An instruction is kept only in the user's own words | `Proof._apply_instruction` | the same, in `toolhost.py` | `test_an_instruction_is_kept_only_in_the_users_words` (both) |
| A site goes out only as built, checked and asked for in the user's newest words | `SiteTools.deliver` | the same, in `toolhost.py`, and only if the engine saw nothing fail or stay open | `test_a_site_nobody_built_is_told_as_unfinished`, `test_a_site_and_the_notes_come_from_the_tools` |
| What the page and the chat get is text from the sandbox | `WorkerEvents`, `clean_*` | the same. A call is shown only when the model's own answer, which passes the server, made it | `test_only_calls_the_model_made_are_shown` |
| Marks (`outside`, `private`) never fall | the worker's turn | the server adds what it knows itself (`engine_turn.py`) | `test_a_request_goes_on_with_the_program_that_began_it` |
| An audit event for each decision | the agent's audit log | the tools' sandbox and the server write their own; the engine's own events are kept beside them | `test_what_was_decided_is_in_the_audit_log` (both) |
| Sign-in and stop are checked before each action | between the worker's steps | before each model call, tool, yes, check and saved step (`_stop_check`) | `test_nothing_begins_once_the_request_was_stopped` |
| Everything ends with the request | the worker's sandbox | the engine's sandbox, the tools' sandbox and the network's sockets | `test_a_stop_ends_the_command_and_keeps_what_was_done` (both) |
| No request without the user's settings | `config.load` in the worker | `engine.privacy` and the tools' sandbox | `test_no_request_starts_when_the_settings_cannot_be_read` |
| One profile never sees another | a sandbox per profile | the same, and one process per request | `test_one_profile_never_sees_another` (both), `test_a_line_that_is_not_the_engines_ends_the_request` |
| A checkpoint stays with its account and its size is bounded | `clean_checkpoint` | `clean_engine_checkpoint`; the chat's own store hands it back | `test_a_cut_request_goes_on_from_its_checkpoint` |
| After a restart nothing runs twice, and what came from outside is still known | the worker's receipts | the engine's state, with the results and the outside text the server kept itself | `test_a_restart_goes_on_without_doing_anything_twice` (both), `test_a_host_only_outside_text_named_stays_shut_after_a_restart_too` |

ADR 0071 also asks the server to publish no site once a request has read text from outside. Jarvis Web does not have that
rule today: many sites are built from pages the user asked it to read. A site goes out only when the user's own newest
words ask for it, under the address they name, and only the exact build that was checked.

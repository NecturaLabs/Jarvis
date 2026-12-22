# Rust test coverage of open comparisons

Each case links by ID to the required **Fixture**, **OS** and **Acceptance**
in [MATRIX.md](MATRIX.md). Use that fixture in the isolated environment described
for each group below. The last column gives a specific observation still needed.
Every case still needs the full comparison on its listed targets. This index
records test definitions, without claiming any run, match or platform support.

Rust references are relative to the repository root. **Component** includes library tests,
simulated peers and in-memory terminal events. **Process** launches a Rust
executable against a fixture. **Missing** means no direct Rust test identified
for that behavior. **Conflict** marks a different expectation in a Rust test.

**Replay** adds a partial two-client fixture in [replay.py](replay.py).
Its `_exercise` uses three successive ACP processes, disposable state, a trusted
project and a loopback gateway. It compares frames, persisted turns and gateway
history for Python/Python, Rust/Rust and both migration directions. A Python
self-check only establishes repeatability. Replay does not exercise live services,
parallel clients, tool calls or audio devices. Separate [loopback checks](README.md#additional-loopback-comparisons)
exercise editor decisions, signed-in diagnostics and document migration.

Run `python -B -m parity.coverage_map` from `cli-rs` to check case IDs and
literal Rust test references. The check cannot establish whether a test runs
on a target or whether its assertions suffice.

## Commands, accounts and storage

Use fresh profiles, scripted loopback responses and a fixed clock. Capture
requests, stdout, stderr, exit status and files after each step. Use separate
processes for competing writers and disposable native profiles for path checks.

| Case | Evidence | Rust test | Behavior in scope | Still compare |
|---|---|---|---|---|
| gap.cli.device | Component | `cli-rs/gateway/tests/offline.rs#browser_grant_existing_login_and_logout` | Pending grant, verification URL and approval | Server precedence, slow-down, expiry and interrupt |
| gap.auth.install | Component | `cli-rs/gateway/tests/offline.rs#browser_grant_existing_login_and_logout` `cli-rs/gateway/tests/offline.rs#signing_in_cannot_overwrite_a_concurrent_device_grant` | Same-server reuse, mismatch and competing grant | Two installers racing over an expired grant |
| gap.auth.refresh | Component | `cli-rs/gateway/tests/offline.rs#rotating_grant_is_shared_by_parallel_clients` `cli-rs/gateway/tests/offline.rs#unauthorized_refreshes_once_only` | Shared rotation and one retry | Cross-process races and unwritable state |
| gap.auth.logout | Component | `cli-rs/gateway/tests/offline.rs#browser_grant_existing_login_and_logout` | Successful revoke and local removal | Offline revoke and unrelated files |
| gap.gateway.probe | Component | `cli-rs/gateway/tests/offline.rs#probe_uses_only_public_metadata_and_quota_windows_are_local` | Models GET, context and vision | Signed-in diagnostics, Spotify and outage |
| gap.gateway.usage | Component | `cli-rs/gateway/tests/offline.rs#probe_uses_only_public_metadata_and_quota_windows_are_local` | Quota formatting and raw reset | Both clocks, pause, download and 429 |
| gap.gateway.spotify | Component | `cli-rs/src/account/parity_tests.rs#spotify_linking_distinguishes_availability_from_linkage` `cli-rs/src/account/parity_tests.rs#spotify_denial_is_a_failed_check_without_a_private_link` | Linking and error output | Compare process output, exit codes and logs |
| gap.cli.print | Process | `cli-rs/tests/runtime.rs#pipe_and_prompt_combine_and_check_the_model_request` `cli-rs/tests/runtime.rs#public_receipts_separate_tool_status_from_audit_details` | Combined prompt and public receipt fields | All tool failure categories |
| gap.gateway.failure | Process | `cli-rs/tests/runtime.rs#agent_limit_keeps_the_public_failed_outcome` `cli-rs/tests/runtime.rs#editor_limit_still_stops_at_max_steps` `cli-rs/tests/runtime.rs#read_only_blocks_unadvertised_write_and_retains_a_receipt` | Unlimited print mode, editor step limit and blocked write receipt | Partial success, uncertain delivery and warning |
| gap.gateway.stream | Component | `cli-rs/gateway/tests/offline.rs#streaming_preserves_fragmented_tools_and_deduplicates_warning` `cli-rs/gateway/tests/offline.rs#broken_draft_or_stream_error_is_final` `cli-rs/gateway/tests/offline.rs#chat_websocket_reuses_connection_compresses_large_requests_and_cancels_in_band` | Fragmented calls, persistent WebSocket compression/cancel and fatal stream errors | Side effects after malformed final bytes |
| gap.gateway.retry | Component | `cli-rs/gateway/tests/offline.rs#refusal_retry_requires_known_non_delivery` | Retry decisions after refusal | Deadline and request counts across disconnects |
| gap.gateway.budgets | Component | `cli-rs/gateway/tests/offline.rs#deadline_includes_waiting_for_headers` `cli-rs/gateway/tests/offline.rs#stalled_headers_and_partial_lines_can_be_cancelled` | Header deadline and stalled stream cancellation | Configured budgets and partial tool credit |
| gap.privacy.paths | Component | `cli-rs/src/profile/parity_tests.rs#native_fallbacks_ignore_relative_roots_and_host_settings` `cli-rs/src/profile/parity_tests.rs#absolute_xdg_roots_take_precedence_independently` | XDG selection with simulated home folders | Run native path checks on all target platforms |
| gap.privacy.memory | Process | `cli-rs/tests/memory.rs#listing_search_and_unused_follow_the_existing_index` `cli-rs/tests/memory.rs#edits_validate_before_mutation_and_audit_only_ids` `cli-rs/tests/memory.rs#changed_while_prompting_is_kept_even_with_the_same_revision` `cli-rs/tests/memory.rs#memory_uses_the_requested_calendar_day_but_keeps_wire_times_in_utc` | Local dates, UTC fields, search, unused, edit audit and stale confirmation | Ranking and newest 20 with identical timestamps |
| gap.privacy.erase | Process | `cli-rs/tests/cli.rs#archive_excludes_sign_in_and_private_editor_and_recovery_data` `cli-rs/src/sessions.rs#forget_invalidates_unsaved_and_ephemeral_sessions` | Unsaved and ephemeral invalidation, account and memory retention | Replay through a live editor after forget |

## Tools, file changes and permissions

Use a scripted gateway and disposable project. Compare advertised tools, calls,
approvals, results and resulting files. Use synthetic documents, a private
preview worker and loopback sites. Stub all online services and record requests.

| Case | Evidence | Rust test | Behavior in scope | Still compare |
|---|---|---|---|---|
| gap.tool.answer | Component | `cli-rs/src/agent/plan_tests.rs#explicit_answer_is_contained_and_only_final_when_alone` `cli-rs/src/agent/plan_tests.rs#answer_can_repeat_after_reminder_without_using_tool_budget` | Explicit no_action answer and reminders | Compare complete replies and absence of side effects |
| gap.tool.groups | Process | `cli-rs/tests/runtime.rs#document_tools_are_core_and_never_accept_implicit_consent` | Core document advertisement | Deferred groups before and after loading |
| gap.tool.plan | Component | `cli-rs/src/agent/plan_tests.rs#plan_replaces_normalized_tasks_and_clears_without_granting_access` `cli-rs/src/agent/plan_tests.rs#invalid_plan_preserves_previous_tasks` `cli-rs/src/agent/plan_tests.rs#unfinished_work_reminds_once_for_plain_and_explicit_answers` `cli-rs/src/agent/plan_tests.rs#only_new_successful_work_replenishes_five_reminders` `cli-rs/src/agent/plan_tests.rs#plan_cannot_override_a_terminal_stop` `cli-rs/src/agent/plan_tests.rs#skipped_check_only_allows_inspection_with_work_left` | Task replacement, reminders, limits and stop conditions | Compare tool batches, visible plans and permission scope |
| gap.tool.remember | Component | `cli-rs/local/tests/local.rs#saved_notes_last_in_their_own_scope_and_hold_only_the_users_words` `cli-rs/src/interactive/compaction_tests.rs#a_note_reaches_later_chats_unless_the_request_read_outside_text` | Scopes, refusals, privacy and later prompts | Two chats saving at once |
| gap.tool.guide | Component | `cli-rs/local/tests/local.rs#arithmetic_and_embedded_guides` | Frontend sections and invalid ID | Remaining guide routes and budget |
| gap.tool.math | Component | `cli-rs/local/tests/local.rs#arithmetic_and_embedded_guides` | Integer result formatting | Localized invalid input |
| gap.tool.time | Component | `cli-rs/src/interactive/compaction_tests.rs#the_clock_is_not_text_from_outside` | Zones, bad zones and origin | The computer's own zone |
| gap.tool.weather | Component | `cli-rs/gateway/src/outlook.rs#weather_gives_now_the_local_time_and_the_days_asked_for` `cli-rs/gateway/src/outlook.rs#a_named_region_picks_among_places_and_a_country_is_sent_back` `cli-rs/gateway/src/outlook.rs#a_broken_forecast_is_an_error_and_no_outside_words_come_through` | Places, days, units, countries and broken answers | The live service |
| gap.tool.sites | Component | `cli-rs/gateway/tests/offline.rs#sites_are_found_by_title_and_changed_at_their_current_revision` `cli-rs/src/interactive/compaction_tests.rs#a_page_cannot_get_a_folder_published` | Lookup, revisions, refusals, an older server and outside text | The live service |
| gap.tool.list | Component | `cli-rs/local/tests/local.rs#files_are_paged_by_characters_and_discovery_is_scoped` | Root listing hides guidance | Nested listing across pages |
| gap.tool.read | Component | `cli-rs/local/tests/local.rs#files_are_paged_by_characters_and_discovery_is_scoped` | Unicode offsets and page reconstruction | Complete lines, stale continuation and citations |
| gap.tool.search | Component | `cli-rs/local/tests/local.rs#files_are_paged_by_characters_and_discovery_is_scoped` | File-scoped Unicode hit | Sibling exclusion and query pagination |
| gap.tool.write | Component | `cli-rs/local/tests/local.rs#exact_edit_needs_current_complete_read_and_restore_checks_postimage` `cli-rs/local/tests/local.rs#replacement_checks_literal_markup_and_unique_passages` | Read prerequisite and unique replacements | Atomic publication and review for each mode |
| gap.file.chunks | Component | `cli-rs/local/tests/local.rs#created_file_continuations_are_bound_to_this_turn_and_current_bytes` | Unicode creation, append, changed bytes and new turn | Interrupted publication and renewed approval |
| gap.file.undo | Component | `cli-rs/local/tests/local.rs#exact_edit_needs_current_complete_read_and_restore_checks_postimage` | Restore checks postimage | Multi-revision undo with unrelated edits |
| gap.tool.command | Component | `cli-rs/local/tests/local.rs#command_status_inventory_repetition_and_outside_origin` `cli-rs/local/tests/local.rs#direct_checks_reject_shell_wrappers_before_an_approval` | Chain stops on failure and rejects wrappers | One approval for the whole chain |
| gap.command.exit | Component | `cli-rs/local/tests/local.rs#bounded_output_and_timeout_keep_the_actual_terminal_status` `cli-rs/local/tests/local.rs#cancellation_leaves_uncertain_receipt_across_restart` | Truncation, timeout and cancellation receipt | Child cleanup and incomplete change inventory |
| gap.command.platform | Component | `cli-rs/local/tests/local.rs#command_status_inventory_repetition_and_outside_origin` | Unix quoted argument and failed check | Native shells and direct argv on each OS |
| gap.tool.create | Process | `cli-rs/documents/tests/documents.rs#create_and_edit_word_table` `cli-rs/documents/tests/documents.rs#names_and_one_private_approval` `cli-rs/tests/runtime.rs#explicit_local_approval_modes_create_document_copies_only` | Document permissions, creation and editing in both migration directions | Platform-specific file behavior |
| gap.tool.edit | Component | `cli-rs/documents/tests/documents.rs#workbook_edits_addresses_as_data_and_aborts_invalid_batches` | Cell editing and invalid batch | All edit modes and original bytes |
| gap.tool.excel | Component | `cli-rs/documents/tests/documents.rs#workbook_redacts_shared_hidden_and_comments_and_refuses_formula_literals` | Hidden and shared values and formulas | Counts and persisted workbook across clients |
| gap.tool.word | Component | `cli-rs/documents/tests/documents.rs#word_redacts_runs_stories_and_scrubs_properties` | Runs, stories and metadata | Complete notes and table coverage |
| gap.tool.pdf | Component | `cli-rs/documents/tests/documents.rs#isolated_poppler_rasterizes_masks_and_rejects_image_inputs` | Raster masks and image refusal | Binary discovery, approval and residual text |
| gap.tool.preview | Component | `cli-rs/media/src/preview/tests.rs#launch_has_a_private_profile_network_and_minimal_environment` `cli-rs/media/src/preview/tests.rs#only_trusted_current_build_can_verify_numbers` | Launch isolation and build freshness | Actual worker and capability filtering |
| gap.tool.inspect | Component | `cli-rs/media/src/preview/tests.rs#rotate_recover_compare_and_discard_pixels_after_edits` | Handle rotation and stale pixels | Interactive screenshot delivery and measurements |
| gap.tool.interact | Component | `cli-rs/media/src/preview/tests.rs#bounded_actions_and_known_keys_only` | Action and key validation | Resulting browser state after each action |
| gap.tool.close | Component | `cli-rs/media/src/preview/tests.rs#partial_response_and_expiry_reap_snapshot` | Failed worker cleanup | Explicit close and session exit |
| gap.tool.serve | Component | `cli-rs/media/src/site.rs#site_requires_approval_and_replaces_only_after_checked_readiness` | Approval and readiness | Session eligibility, trust changes and shutdown |
| gap.tool.websearch | Component | `cli-rs/gateway/tests/remote_contracts.rs#web_search_preserves_only_returned_sources_and_refusal` | Direct web search | Authorized query, sources and origin |
| gap.tool.webread | Component | `cli-rs/gateway/tests/offline.rs#search_fallback_avoids_private_paths_and_respects_denials_and_quotas` | Fallback restrictions and limits | Attribution and absence of refused citations |
| gap.tool.redditsearch | Component | `cli-rs/gateway/tests/remote_contracts.rs#reddit_search_preserves_scope_and_post_ids_and_obeys_denial` | Reddit search | Scope, post IDs and denial |
| gap.tool.redditread | Component | `cli-rs/gateway/tests/offline.rs#research_filters_scope_and_spotify_uses_the_account_route` | Post ID and fallback scope | Quota stop and exact references |
| gap.tool.play | Component | `cli-rs/gateway/tests/remote_contracts.rs#play_preserves_selection_and_ownership` | Playback selection | Kinds, query, artist, ownership and origin |
| gap.tool.transport | Component | `cli-rs/gateway/tests/offline.rs#research_filters_scope_and_spotify_uses_the_account_route` | Pause route, body and origin | Resume, skip counts and unsuccessful actions |
| gap.tool.seek | Component | `cli-rs/gateway/tests/remote_contracts.rs#seek_keeps_absolute_and_relative_seconds` | Seek | Absolute and relative bounds |
| gap.tool.volume | Component | `cli-rs/gateway/tests/remote_contracts.rs#volume_distinguishes_percent_from_signed_delta` | Volume | Percent and signed delta limits |
| gap.tool.order | Component | `cli-rs/gateway/tests/remote_contracts.rs#order_preserves_shuffle_and_repeat_modes` | Order | Shuffle boolean and repeat enum |
| gap.tool.library | Component | `cli-rs/gateway/tests/remote_contracts.rs#queue_preserves_options_and_like_targets_current_track` | Queue and like | Queue fields and empty like arguments |
| gap.tool.musicread | Component | `cli-rs/gateway/tests/remote_contracts.rs#playlists_and_playback_detail_are_read_only` | Music queries | Playlist and playback fields without mutation |
| gap.tool.remoteinfo | Component | `cli-rs/gateway/tests/offline.rs#only_the_full_escaped_result_for_the_right_call_enables_an_edit` | Delivered read bound to call | References and revisions across requests |
| gap.tool.remotewrite | Component | `cli-rs/gateway/tests/offline.rs#conflict_consumes_the_read_and_bad_receipt_is_uncertain` | Conflict and uncertain receipt | Create collision and replacement approval |
| gap.tool.remotedelete | Component | `cli-rs/gateway/tests/offline.rs#bad_or_partial_reads_and_old_servers_never_allow_deletion` | Partial reads and old routes | Exact approval and deletion receipt |
| gap.tool.artifactnew | Component | `cli-rs/gateway/tests/offline.rs#artifact_crud_uses_shared_read_revision_and_conditional_delete` | Category and generated path | Byte identity, approval and collision |
| gap.tool.artifactlist | Component | `cli-rs/gateway/tests/offline.rs#artifact_crud_uses_shared_read_revision_and_conditional_delete` | Filtered listing | Empty list versus service failure |
| gap.tool.artifactchange | Component | `cli-rs/gateway/tests/offline.rs#artifact_crud_uses_shared_read_revision_and_conditional_delete` | Conditional update and delete | Conflicts versus absent receipts |
| gap.permissions.trust | Component | `cli-rs/local/tests/local.rs#explicit_trust_and_fixed_read_only` | Untrusted denial and granted listing | Directory replacement during approval |
| gap.permissions.external | Component | `cli-rs/local/tests/local.rs#scopes_and_refusals_do_not_grant_other_actions` | External folder scope and mode reset | New session and separate command approval |
| gap.permissions.guidance | Component | `cli-rs/local/tests/local.rs#preferences_are_confined_to_the_exact_trusted_project_and_client_config` | Project and client guidance scope | Discovery after invalid or linked guidance |
| gap.permissions.controls | Component | `cli-rs/local/tests/local.rs#shell_and_direct_approvals_cannot_be_redirected_after_refusal` `cli-rs/local/tests/local.rs#validate_before_prompt_and_mask_receipts` | Redirect denial and pre-prompt checks | Separate edit and command decisions |
| gap.permissions.origin | Component | `cli-rs/local/tests/local.rs#command_status_inventory_repetition_and_outside_origin` | YOLO and YOLOFR repeats and provenance | Independent remote approval |
| gap.recovery.crash | Component | `cli-rs/local/tests/local.rs#restart_reconciles_only_matching_pending_edits_and_never_replays` | Pending edits across restart without blocking retries | Recovery guidance and retry behavior across resume and compact |
| gap.recovery.full | Component | `cli-rs/local/tests/local.rs#rollback_history_survives_compaction_and_preserves_replay_protection` `cli-rs/local/tests/local.rs#failed_receipt_storage_does_not_allow_side_effects` | Receipt retention and storage failure | Full journal and distinct public reasons |

## Terminal and slash commands

Use a private PTY or native console, a scripted gateway and fake clipboard,
browser, telemetry and audio devices. Compare screen cells, submitted events,
persisted state and the transcript after exit. Include redirected input and output.

| Case | Evidence | Rust test | Behavior in scope | Still compare |
|---|---|---|---|---|
| gap.terminal.start | Component | `cli-rs/terminal/src/tests.rs#plain_trust_review_precedes_any_chat_input_and_redirects_fail_closed` | Trust before plain input | First frame and responsiveness during probes |
| gap.terminal.restore | Component | `cli-rs/src/sessions.rs#exact_terminal_id_takes_precedence_over_ambiguous_prefixes` `cli-rs/src/sessions.rs#timing_follows_the_turn_uid_and_stays_local` | ID priority and local timing | Cross-folder selection, effort and invalid IDs |
| gap.terminal.input | Component | `cli-rs/terminal/src/tests.rs#slash_completion_is_stable_and_config_is_local` `cli-rs/terminal/src/tests.rs#persisted_recall_is_independent_of_conversation_and_restores_the_draft` | Completion and recalled draft | Multiline keys, file completion and EOF |
| gap.terminal.paste | Component | `cli-rs/terminal/src/tests.rs#marker_ownership_survives_cancel_and_history_but_never_retyping` `cli-rs/terminal/src/tests.rs#persist_only_accepted_input_and_never_bodies_or_generated_commands` | Marker identity and history filtering | Selected replacement and delivered text |
| gap.terminal.media | Component | `cli-rs/terminal/src/tests.rs#only_deliberate_media_pastes_attach_and_labels_do_not_become_text` `cli-rs/media/src/attachments.rs#video_uses_four_silent_seeks_on_the_same_private_file` `cli-rs/src/interactive/slash_tests.rs#submitted_media_is_private_reusable_and_referenced_after_resume` | Image copies, transcript paths, resume and erasure | Native clipboards and video migration |
| gap.terminal.follow | Component | `cli-rs/terminal/src/tests.rs#followup_queue_edit_and_interrupt_are_ordered` | Steer, queue and interrupt ordering | All shortcuts under both preferences |
| gap.terminal.modes | Component | `cli-rs/terminal/src/tests.rs#read_only_never_cycles_but_ask_wraps_in_five_changes` | Cycle and fixed read-only | Registry rebuild and grant reset |
| gap.terminal.shell | Component | `cli-rs/terminal/src/tests.rs#never_execute_commands_or_send_media_as_followups` | Busy input blocks shell follow-ups | Idle shell approval, exit and cancellation |
| gap.terminal.approval | Component | `cli-rs/terminal/src/tests.rs#every_approval_page_must_be_visible_and_size_change_resets_review` `cli-rs/terminal/src/tests.rs#approval_default_is_deny_and_shortcuts_cannot_consent_alone` | Page review and default denial | Pre-buffered consent and exact diff |
| gap.terminal.render | Component | `cli-rs/terminal/src/tests.rs#native_history_contains_one_canonical_answer_and_coloured_diff` `cli-rs/src/interactive/slash_tests.rs#a_paused_stream_reports_activity_without_committing_words` | Final answer and activity without provisional text during a gateway pause | Interrupted turns and errors |
| gap.terminal.review | Component | `cli-rs/terminal/src/tests.rs#interaction_reveals_no_tool_details_until_requested` | Tool detail disclosure | Net changes, later checks and collapsed repeats |
| gap.terminal.resize | Component | `cli-rs/terminal/src/tests.rs#resize_matrix_keeps_one_prompt_rules_and_status` `cli-rs/terminal/src/tests.rs#resizing_a_live_session_preserves_edit_position_scroll_and_menu_focus` | Unicode draft, scrolling, jump and settings focus across width and height changes | Native consoles on each target |
| gap.terminal.pointer | Component | `cli-rs/terminal/src/tests.rs#mouse_reverse_drag_highlights_wide_characters_without_opening_links` | Wide selection without link activation | Clipboard and revealed destination |
| gap.terminal.colors | Component | `cli-rs/terminal/src/tests.rs#controls_and_hidden_links_are_not_executable_content` `cli-rs/terminal/src/tests.rs#plain_config_supports_numbered_selections_and_has_no_escapes` | Controls, links and plain settings | Redirects and terminal color settings |
| gap.terminal.footer | Component | `cli-rs/terminal/src/tests.rs#metrics_fit_and_only_values_use_threshold_colours` | Sample resource formatting | Trusted commit identity and worker teardown |
| gap.terminal.windows | Component | `cli-rs/terminal/src/tests.rs#wsl_counters_never_look_like_host_metrics_even_in_a_narrow_footer` `cli-rs/terminal/src/monitor.rs#linux_release_identifies_guest_counters_without_a_shell` `cli-rs/terminal/windows/src/native.rs#native_reading_starts_without_cpu_and_has_physical_memory` `cli-rs/terminal/windows/src/lib.rs#selects_busiest_engine_on_one_adapter_and_omits_unavailable_gpu` | WSL labels, Windows CPU and memory, per-engine GPU load | Live WSL and Windows Terminal scroll, clear and real graphics hardware |
| gap.slash.help | Component | `cli-rs/terminal/src/tests.rs#narrow_help_keeps_command_and_description_separate_after_reflow` | Narrow command descriptions | Complete hotkeys and unknown-command refusal |
| gap.slash.config | Component | `cli-rs/terminal/src/tests.rs#config_model_cancel_returns_to_the_filtered_menu_and_current_model` `cli-rs/terminal/src/tests.rs#plain_config_supports_numbered_selections_and_has_no_escapes` | Filtered menu return and plain selection | Options alias and selected row |
| gap.slash.clear | Component | `cli-rs/src/interactive/slash_tests.rs#clear_starts_fresh_and_preserves_saved_history` | Clearing an active session | History retained while grants and context reset |
| gap.slash.resume | Component | `cli-rs/terminal/src/tests.rs#plain_resume_prints_the_loaded_conversation_before_the_next_prompt` | Restored transcript order | Picker, recovery and failed resume |
| gap.slash.rename | Component | `cli-rs/terminal/src/tests.rs#bare_rename_prompts_inline_and_can_be_cancelled_without_submitting` `cli-rs/terminal/src/tests.rs#plain_rename_prompts_and_normalizes_the_session_name` | Prompt normalization and cancellation | Persistence and late automatic title |
| gap.slash.effort | Component | `cli-rs/src/interactive/slash_tests.rs#effort_persists_each_choice_and_rejects_unknown_values` | Effort command handling | Each value, invalid input and restart |
| gap.slash.model | Component | `cli-rs/terminal/src/tests.rs#config_model_cancel_returns_to_the_filtered_menu_and_current_model` | Model menu cancellation | Selection, metadata and failure disclosure |
| gap.slash.usage | Component | `cli-rs/terminal/src/tests.rs#loading_tabs_allow_navigation_and_refresh_only_on_demand` | Resize and explicit refresh | Partial windows and reset clock |
| gap.slash.spotify | Component | `cli-rs/src/interactive/slash_tests.rs#spotify_explains_invalid_actions_before_sign_in` | Interactive linking | Default, login, logout and malformed action |
| gap.slash.wake | Component | `cli-rs/src/interactive.rs#wake_without_an_explicit_start_or_stop_is_only_a_status_query` | Status versus explicit change | Listener state and disabled voice |
| gap.slash.trust | Component | `cli-rs/src/interactive/slash_tests.rs#removed_commands_are_unknown` | Not a native command | None in the native chat |
| gap.slash.status | Component | `cli-rs/terminal/src/tests.rs#plain_commands_print_structured_account_and_session_reports` | Plain session ID | Full connected and unreachable reports |
| gap.slash.recovery | Component | `cli-rs/src/interactive/slash_tests.rs#removed_commands_are_unknown` | Not a native command | None in the native chat |
| gap.slash.sources | Component | `cli-rs/src/interactive/slash_tests.rs#removed_commands_are_unknown` | Not a native command | None in the native chat |
| gap.slash.steps | Component | `cli-rs/src/interactive/slash_tests.rs#removed_commands_are_unknown` | Not a native command | None in the native chat |
| gap.slash.compact | Component | `cli-rs/src/interactive/slash_tests.rs#compact_keeps_the_latest_exchange_and_refreshes_saved_context` `cli-rs/src/interactive/slash_tests.rs#compact_preserves_history_on_empty_summary_or_concurrent_save` `cli-rs/src/interactive/slash_tests.rs#compact_without_older_turns_keeps_the_current_exchange` | Latest exchange, saved context, empty reply and competing writer | Compare the displayed context after resuming in each client |
| gap.slash.context | Component | `cli-rs/src/interactive/slash_tests.rs#context_reports_turns_budgets_and_summary_state` | Context report | Summary state and token accounting |
| gap.slash.followups | Component | `cli-rs/src/interactive/slash_tests.rs#enter_while_working_is_saved_from_settings` | Choice saved from `/config` | Invalid option |
| gap.slash.clock | Component | `cli-rs/terminal/src/tests.rs#slash_completion_is_stable_and_config_is_local` | Settings submit a 24h command | Time reformatting and unchanged raw values |
| gap.slash.exit | Component | `cli-rs/terminal/src/tests.rs#plain_stream_replaces_deltas_and_denies_redirected_approval` | Plain exit emits an exit event | Quit alias, completion, worker cleanup and saved state |

## Editor protocol

Drive real pipes with a JSON-RPC peer and simulated account. Record ordered frames
and session state across shutdown. Add stalled readers and competing writers
where the matrix requires them. Replay rows name the exercised steps below.

| Case | Evidence | Rust test | Behavior in scope | Still compare |
|---|---|---|---|---|
| gap.cli.acp | Process | `cli-rs/tests/runtime.rs#editor_stdio_replays_only_the_checked_reply` | Coding flag opens ACP | Invalid flags and per-thread overrides |
| gap.rpc.initialize | Process + Replay | `cli-rs/tests/runtime.rs#editor_stdio_replays_only_the_checked_reply` | Replay init and restart, v1 response | Malformed and repeated initialization |
| gap.rpc.new | Process + Replay | `cli-rs/tests/runtime.rs#editor_stdio_replays_only_the_checked_reply` | Replay new with trusted absolute project | Invalid roots, untrusted access and bridge offers |
| gap.rpc.restore | Process + Replay | `cli-rs/tests/runtime.rs#editor_cancellation_metadata_and_idempotent_close_match_python` | Silent resume, duplicate load, changed account and recovery after disconnect | Retention, changed root and simultaneous clients |
| gap.rpc.prompt | Process + Replay | `cli-rs/tests/runtime.rs#editor_stdio_replays_only_the_checked_reply` | Ordered file link and multiline text, missing file, audio and mixed image rejection | Untrusted projects and embedded context |
| gap.rpc.frames | Process + Replay | `cli-rs/tests/runtime.rs#editor_ids_settle_reads_and_denied_edits_without_printing_file_bodies` | Correlated tool updates, Replay checks text and end_turn | Failure after draft and hidden reasoning |
| gap.rpc.decide | Process | `cli-rs/tests/runtime.rs#editor_ids_settle_reads_and_denied_edits_without_printing_file_bodies` | Rejection bound to call and path | Stale, ambiguous and separate remote decisions |
| gap.rpc.form | Process | `cli-rs/tests/runtime.rs#editor_replacements_require_an_explicit_review_of_both_versions` `cli-rs/tests/runtime.rs#editor_rejects_ambiguous_or_expired_review` | Both versions, expiry, cancellation, conflicting edits and ambiguous replies | Cross-platform editor hosts |
| gap.rpc.configure | Process + Replay | `cli-rs/tests/runtime.rs#editor_cancellation_metadata_and_idempotent_close_match_python` `cli-rs/tests/runtime.rs#editor_failed_effort_change_keeps_the_previous_choice` | Saved and rejected effort changes, legacy model selection | Model label fallback across clients |
| gap.rpc.cancel | Process + Replay | `cli-rs/tests/runtime.rs#editor_cancellation_metadata_and_idempotent_close_match_python` | Idle cancel, repeated close, stalled reply cancellation and EOF | Permission wait and EOF during rotation |
| gap.editor.errors | Process + Replay | `cli-rs/tests/runtime.rs#editor_distinguishes_gateway_limits_and_busy_without_leaking_details` | Limit and busy codes, Replay bad and missing errors | Remaining error codes and recovery |
| gap.editor.concurrent | Process + Replay | `cli-rs/tests/runtime.rs#slow_editor_metadata_keeps_the_control_channel_available` `cli-rs/tests/runtime.rs#editor_disconnect_does_not_wait_for_a_full_output_pipe` | Stalled metadata, blocked output and overlapping prompts | Concurrent sessions in different projects |

## Voice and distribution

Use generated PCM and WAV data, fake devices and a local transport peer with
audio disabled. Run distribution comparisons in disposable installations with
synthetic releases and a local update site. Inspect both payload and installed tree.

| Case | Evidence | Rust test | Behavior in scope | Still compare |
|---|---|---|---|---|
| gap.voice.wake | Component | `cli-rs/voice/src/vad.rs#cache_rejects_bad_downloads_repairs_corruption_and_reuses_verified_bytes` | VAD cache integrity | Wake metadata, reported path and requested downloads |
| gap.voice.listen | Process | `cli-rs/tests/runtime.rs#standalone_listener_checks_login_and_discloses_capture_before_starting` `cli-rs/src/audio.rs#listener_reports_recoverable_errors_and_only_speaks_final_turns` | Signed-out and muted startup, simulated final transcript, speech selection and errors | Interrupt and resume through the full capture loop |
| gap.voice.inline | Process | `cli-rs/tests/runtime.rs#disabled_voice_precedes_even_an_explicit_listen` | Conflicting flags | Configured listening and idle handoff |
| gap.voice.ptt | Component | `cli-rs/voice/src/stream.rs#dictation_flushes_once_then_returns_only_final_words` `cli-rs/voice/src/stream.rs#cancelled_dictation_abandons_the_socket_without_sending_stop` | Final dictation and socket cancellation | Key timing, preparation failure and cleanup |
| gap.voice.bursts | Component | `cli-rs/voice/src/vad.rs#default_hysteresis_includes_exactly_25_pre_roll_and_32_hangover_windows` `cli-rs/voice/src/stream.rs#wake_stream_keeps_silence_local_and_returns_to_filtering_after_each_turn` `cli-rs/voice/src/stream.rs#interrupted_wake_burst_leaves_pending_audio_unsent` | Window counts, resumed filtering and unsent audio after cancellation or disconnect | Compare recovery with a fresh connection |
| gap.voice.stream | Component | `cli-rs/gateway/tests/offline.rs#voice_uses_the_active_device_without_opening_audio_hardware` `cli-rs/gateway/tests/offline.rs#wake_connection_recovers_after_rejection_and_interrupted_burst` | Rejected handshake, dropped burst and fresh socket | Full fake capture loop |
| gap.voice.speech | Component | `cli-rs/voice/src/lib.rs#blank_or_cancelled_speech_never_plays_or_starts_more_requests` `cli-rs/voice/src/audio/helper.rs#failed_player_and_missing_recorder_are_recoverable` | Blank text and device failure | Unavailable gateway and playback release |
| gap.life.package | Process | `cli-rs/distribution/tests/package.rs#signs_immutable_six_target_archives_and_pins_both_bootstraps` | Packaging CLI signs placeholder payloads | Real artifact contents and entry point per target |
| gap.life.install | Component | `cli-rs/distribution/src/tests.rs#failed_first_probe_does_not_publish_a_dead_command` | Failed probe blocks publication | Actual shell installers, PATH and sign-in retry |
| gap.life.voice | Component | `cli-rs/voice/src/vad.rs#cache_rejects_bad_downloads_repairs_corruption_and_reuses_verified_bytes` `cli-rs/voice/src/vad.rs#cancellation_during_download_preserves_cache` | The native build includes the voice engine and caches the verified VAD model on demand | Compare first use and offline restart on each installed build |
| gap.cli.update | Component | `cli-rs/distribution/src/tests.rs#interrupted_and_stale_updates_preserve_the_running_and_selected_releases` | Stale and interrupted releases, signed upgrade script rejects a truncated archive | Unmanaged output, manifest errors and request headers |
| gap.life.automatic | Component | `cli-rs/distribution/src/tests.rs#exit_updates_apply_only_a_finished_download_from_the_same_session` | Same-session staged activation | Running notice and failed activation |
| gap.life.launch | Component | `cli-rs/distribution/src/tests.rs#interrupted_and_stale_updates_preserve_the_running_and_selected_releases` | Live lease and retained release | Replacement during launch and stale lease removal |
| gap.cli.purge | Conflict | `cli-rs/tests/runtime.rs#standalone_removal_preserves_the_shared_device` `cli-rs/tests/runtime.rs#native_purge_reports_only_removed_directories_and_keeps_shared_state` | Native purge keeps shared login and unrelated files and reports removals | Python clears sign-in on explicit confirmation |

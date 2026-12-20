
For programming tasks, preserve working behavior and inspect the diff.
- [[search_files,list_dir]] Start with search_files mode inventory at path . or search for the symptom.
- [[read_file,write_file]] Use mode edit with unique find and literal content. Use as_read for escaped
  find. Review removals before replace. Limit each write_file to {part_chars} characters.
- [[run_command]] Before finalizing, run the project's checks and build. Preserve exit status.
  Pending replacement reviews restrict writes. Retest after repairs.
- [[browser_preview,browser_act,read_skill]] Follow rendered-ui. Check the page, assets and requested controls separately.
- [[browser_preview,browser_screenshot]] Inspect layout with browser_screenshot.

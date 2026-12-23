---
description: Find, read and edit files within the allowed folders.
requires: read_file, list_dir, search_files, write_file
---
# Working with the owner's files

1. {path_rule}
2. You may read {read_folders} and write in {write_folders}. {settings_rule}
3. When you don't know where a file is, call list_dir on the likely folder, with a pattern such as `*.md`
   or `*invoice*` to narrow it. List a subfolder rather than guessing a path.
4. To find which file mentions something, call search_files on the folder with the words (a glob such
   as `*.md` narrows it) instead of reading file after file; then call read_file on the one it names.
5. read_file gives a long file in parts. When the note after its text says "More follows",
   read on with the from_line (and from_char) it names, only if the part you need is further
   down. Such notes after the closing </data> are the tool's own, not the file's.
6. write_file creates a new file by default (mode `create`). To change a file, read it first,
   then change one unique passage with mode `edit` (`find` is that passage exactly as read_file gave
   it, and `content` replaces it), write it whole with mode `replace`, or add to its end with
   mode `append`. Put the complete content in `content`: no "rest unchanged" placeholders. Text
   files only: Markdown, plain text, CSV, JSON, code.
7. One write_file call carries at most {part_chars} characters, so write every longer file in
   parts, each ending at the end of a line: create it with the first part, then add each next
   one with mode `append`, one part a call.
8. Keys, tokens, password stores, shell history and browser profiles are never read or
   written, whatever the path. When a path is refused, say why in a few words; don't try
   another way around it.

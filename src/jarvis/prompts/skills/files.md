---
description: How to find, read and write the owner's files on this PC.
---
# Working with the owner's files

1. Paths start at the owner's home: `~/Documents/notes.md` or `Documents/notes.md`. The usual
   folders are ~/Documents, ~/Downloads, ~/Pictures, ~/Music, ~/Videos and ~/Projects.
2. Not sure where a file is: list_dir the likely folder, with a pattern such as `*.md` or
   `*invoice*`; list a subfolder rather than guess a path. Nothing found: try a broader pattern
   or the folder above before saying it isn't there.
3. read_file gives a long file in parts; read on from the from_line (and from_char) it names
   only if what you need is further down. Read each file once: what you read stays above.
4. write_file: mode create for a new file. To change one, read it first, then mode edit for one
   passage (find copied exactly from what read_file gave, enough of it to be found once),
   replace to rewrite it whole, append to add to its end. Full content, no "rest unchanged".
   Text files only. A write that succeeded is done: don't read the file back to check.
5. Several files to read or folders to list that don't depend on each other: ask for them all in
   one step.
6. A refused path: say why in a few words; don't try another way around it.

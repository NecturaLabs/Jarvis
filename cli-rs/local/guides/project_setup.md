Set the project up the way its ecosystem expects, so any developer
finds their way at once. In an existing project its own conventions win: copy its layout, naming,
package manager, test style and formatter, and look for a helper or package it already has before
adding one.

New project: use the official scaffolder or the standard layout of the language, with source,
tests and static files in their usual places and only entry files and config at the top. Group
code by what it does. Give rules, drawing, sound, storage and screens their own small files with
clear names, keep logic apart from the interface so a test can run it, and make a folder only
when it has files to hold. A small page or game needs no scaffolder, bundler or
server of its own: index.html, a stylesheet, a few JavaScript modules and tests are enough. Avoid
one huge file, catch-all names such as misc or helpers2, and
copies such as app-old or final2. Skip layers and options nobody asked for.

Set up the linter below before the first feature file. Added at the end, it finds everything at
once.

Add a .gitignore for dependencies, build output, caches, logs and .env. Keep one lockfile from
one package manager. Give the usual commands their usual names: dev, build, test, lint. Write a
short README with what it is, how to run it and how to test it. Keep secrets out of the code and
show their names in .env.example. Start git or commit only when asked.

Store times in UTC and money in whole minor units. Name any stub or unfinished part in the code
and in your answer, and never fake a result.

Add a package only when it saves real work. Pick a maintained one, add it with the package
manager rather than by hand, and separate development tools from what ships.

Tidy as you go. When you replace something, remove the old version and its imports, styles,
assets and packages in the same step. Remove what the scaffolder left and the project does not
use: demo pages, sample logos, starter styles and a template README. Search for uses before each
removal.

Before finishing, list the files, compare them with what you set out to make, and account for
each one. Remove your leftover test scripts, screenshots, logs, debug prints and commented-out
code. Then run the build and tests again, because a removal can break them.

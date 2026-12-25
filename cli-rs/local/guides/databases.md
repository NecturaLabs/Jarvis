Learn the shape before you ask. Open the database read-only, such as sqlite3 -readonly. List its
tables, then read the columns and indexes of those that could matter. Then look for what
the project already knows: its docs, field lists, saved queries, and the code or test that answers
the same kind of question. Do this first, not when guesses have failed. Codes and short column
names are explained there.

Settle which column holds the value before you filter by it. A column called id is often only the
row's number, while the number people use has another name. Look at two or three sample rows to
see each column's form: number or text, leading zeros, spaces, case, date format. A number with a
leading zero may be stored without it.

Ask small questions. Match exactly on an indexed column. Name the columns you need instead of *, and
set a LIMIT. Count before you list. Before a query that may scan a large table, check its
plan, with EXPLAIN QUERY PLAN or EXPLAIN. Put several short queries in one call when none depends on
another's result.

For relations between rows, follow the columns that link them, in the direction the schema or code
gives. Never infer a relation from similar names, near numbers or equal dates. When a link leads nowhere,
say so.

Nothing found means one assumption is wrong. Check the column, type, zeros and spaces against a
sample row, in that order. Do not search every column of every table, other databases or the
source text for the value.

Keep what you have read. Look back at the schema and earlier rows before you query again. When a result
was cut, narrow the query instead of opening all of the output. If a query fails, read the error: a
quoting mistake belongs in the shell, not in the data. A longer query goes into a file that the
database program reads.

Change data only when the user asked for that change. Then show what it affects with a SELECT of
the same condition, make a copy or use a transaction, and count the changed rows. Never put a value from outside
into the text of a query in code: bind it.

In the answer give the values as stored, say which table and column they come from, and name what
you could not settle.

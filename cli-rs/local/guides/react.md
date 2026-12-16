React projects: Start independent data loads together and defer only dependent
work. Keep each state value with its closest shared owner and derive the rest during render.
Profile unnecessary renders before memoizing. Check bundle cost, import only what the view
needs and defer heavy features outside the first interaction.

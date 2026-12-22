React projects: Start independent data loads together and defer only dependent
work. Keep each state value with its closest shared owner and derive the rest during render.
Profile unnecessary renders before memoizing. Check bundle cost, import only what the view
needs and defer heavy features outside the first interaction. Set state from its
previous value when the new one depends on it, and never change a state object in place. Use
effects only to reach something outside React and clean them up. Give list rows stable keys and
every button a type.

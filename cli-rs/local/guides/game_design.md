Make the first version look and play like a finished commercial game.
Working rules alone are half of the job. Before coding, list what players of this genre expect:
standard controls, helpers, scoring, difficulty and modes. A falling-block game, for example,
needs a hold slot, several upcoming pieces, a clear landing shadow, a short delay before a piece
locks, wall kicks and an even mix of pieces. Build every item on that list or leave it out of the
report.

Open it in the preview as soon as something moves, before the extras. A game that crashes on its
start screen is cheap to fix then.

Look: choose one theme and carry it through background, pieces, type and effects. Size the play
field from the window height so it fills most of the screen on a desktop and a phone, with the
title and status centered around it as one composition. Leave no large empty area and use no
fixed page width. Give pieces depth with light and dark edges, shading or glow. Flat squares in
default colors look unfinished. Keep the field calm so the action stands out. Draw on a canvas
scaled by devicePixelRatio when many things move.

Feel: answer every action at once with motion, and with sound where it fits. Ease moves, flash
and shake lightly on impact, animate clears, hits, points and level changes. Generate short
sounds with Web Audio after the first key press and offer a mute button. Keep reduced motion
calm.

Play: run the rules in fixed steps apart from drawing with requestAnimationFrame. Repeat held
keys after a short delay, stop keys from scrolling the page and add touch controls. Pause when
the window loses focus. Include a start screen, pause, game over with a quick restart and a saved
best score. The keys a player hammers in play, such as the drop key, must not leave the game over
screen. Keep the first ten seconds easy and speed up in steps a player can feel. A loss is
the player's mistake: show dangers early enough to react and let no single key press end a round
by surprise. Move fast things in several small steps so they cannot pass through others.

Before finishing, test the rules with a script. Then play in the preview. It opens the project
folder as it is, so make no copy of it for that and add no debug output. Steps: start, move, score,
pause, lose and restart. Look at screenshots of the start screen, the middle of a game and game
over at desktop and phone sizes, and check that every panel and slot is filled and nothing is cut
off. Compare them with a polished game of the same kind, name the
three weakest points to yourself, fix them and look again. Report only features you saw working
on the screen.

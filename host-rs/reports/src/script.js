
const root = document.documentElement;
const theme = document.querySelector('#theme');
const dark = matchMedia('(prefers-color-scheme: dark)');
function syncTheme() {
  const active = root.dataset.theme ? root.dataset.theme === 'dark' : dark.matches;
  theme.setAttribute('aria-pressed', active);
  theme.title = active ? 'Switch to light theme' : 'Switch to dark theme';
}
theme.onclick = () => {
  root.dataset.theme = theme.getAttribute('aria-pressed') === 'true' ? 'light' : 'dark';
  syncTheme();
};
dark.addEventListener('change', syncTheme);
syncTheme();
theme.hidden = false;

const menu = document.querySelector('#menu');
const nav = document.querySelector('nav');
const rail = document.querySelector('aside');
const links = [...nav.querySelectorAll('a')];
const sections = links.map(link => document.getElementById(decodeURIComponent(link.hash.slice(1))));
const index = document.querySelector('#index');
const progress = nav.querySelector('progress');
progress.max = links.length;
progress.hidden = false;

const sheet = document.querySelector('#sheet');
const closeButton = document.querySelector('#close');
function closeSheet() {
  sheet.close();
  menu.setAttribute('aria-expanded', 'false');
}
menu.onclick = () => {
  sheet.showModal();
  menu.setAttribute('aria-expanded', 'true');
  closeButton.focus();
};
sheet.oncancel = closeSheet;
sheet.onclick = event => {
  if (event.clientX > sheet.getBoundingClientRect().right) closeSheet();
};
closeButton.onclick = closeSheet;
nav.onclick = event => {
  if (sheet.open && event.target.closest('a') && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
    closeSheet();
  }
};
for (const button of document.querySelectorAll('.select-code')) {
  button.hidden = false;
  button.onclick = () => {
    const code = button.closest('figure').querySelector('code');
    window.getSelection().selectAllChildren(code);
  };
}

function revealCurrent(link) {
  if (!menu.hidden || rail.contains(document.activeElement)) return;
  const {top, bottom} = link.getBoundingClientRect();
  if (top < 8 || bottom > rail.clientHeight - 8) {
    rail.scrollTop += top - Math.max(8, (rail.clientHeight - (bottom - top)) / 2);
  }
}

function track() {
  const atEnd = scrollY > 0 && innerHeight + scrollY >= root.scrollHeight - 2;
  let i = sections.findLastIndex(section => section.getBoundingClientRect().top <= innerHeight * .25);
  if (atEnd) {
    const target = sections.indexOf(document.querySelector(':target')?.closest('section'));
    i = target >= 0 && sections[target].getBoundingClientRect().top >= -2 ? target : links.length - 1;
  }
  i = Math.max(0, i);
  if (links[i].hasAttribute('aria-current')) return;
  nav.querySelector('[aria-current]')?.removeAttribute('aria-current');
  links[i].setAttribute('aria-current', 'location');
  progress.value = i + 1;
  index.textContent = 'Section ' + (i + 1) + ' of ' + links.length;
  requestAnimationFrame(() => revealCurrent(links[i]));
}

// Follow the CSS layout, including when only the reader's font size changes.
let sidebar;
function layout() {
  const wide = getComputedStyle(rail).position === 'sticky';
  if (wide !== sidebar) {
    sidebar = wide;
    const focused = document.activeElement;
    menu.hidden = wide;
    if (sheet.open) closeSheet();
    (wide ? rail : sheet).append(nav);
    if (!wide && nav.contains(focused)) menu.focus();
    if (wide && (focused === menu || sheet.contains(focused) || nav.contains(focused))) {
      (nav.querySelector('[aria-current]') || links[0]).focus();
    }
  }
  track();
  if (wide) revealCurrent(nav.querySelector('[aria-current]'));
}
const size = new ResizeObserver(layout);
size.observe(rail);
size.observe(document.querySelector('main'));
layout();
let frame;
function schedule() {
  cancelAnimationFrame(frame);
  frame = requestAnimationFrame(track);
}
addEventListener('scroll', schedule);
addEventListener('resize', schedule);
addEventListener('hashchange', schedule);

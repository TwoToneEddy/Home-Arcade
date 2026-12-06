// Keep the server's JSON representation while editing one argument or installer at a time.
const argsInput = document.querySelector('[name="args"]');
const prereqInput = document.querySelector('[name="prerequisites"]');

function element(tag, text) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  return node;
}
function addButton(text, action) {
  const node = element('button', text);
  node.type = 'button';
  node.className = 'secondary';
  node.addEventListener('click', action);
  return node;
}
function editor(input, title) {
  const section = element('fieldset');
  section.className = 'option-editor';
  section.append(element('legend', title));
  const original = input.closest('label');
  original.after(section);
  original.hidden = true;
  return section;
}
function argumentsEditor(section, values, changed) {
  const list = element('div');
  function row(value, focus) {
    const group = element('div');
    group.className = 'arg-row';
    const input = element('input');
    input.value = value;
    input.setAttribute('aria-label', 'Argument');
    input.addEventListener('input', changed);
    group.append(input, addButton('Remove', () => { group.remove(); changed(); }));
    list.append(group);
    if (focus) { input.focus(); changed(); }
  }
  values.forEach(value => row(value, false));
  section.append(list, addButton('Add argument', () => row('', true)));
  return () => Array.from(list.querySelectorAll('input'), node => node.value);
}

const getArgs = argumentsEditor(editor(argsInput, 'Launch arguments'), JSON.parse(argsInput.value),
  () => { argsInput.value = JSON.stringify(getArgs()); });
const prerequisites = editor(prereqInput, 'Prerequisite installers');
const rows = element('div');
prerequisites.append(rows);
const entries = new Map();
function updatePrerequisites() {
  prereqInput.value = JSON.stringify(Array.from(entries.values(), read => read()));
}
function addPrerequisite(data, focus) {
  const block = element('div');
  block.className = 'installer-row';
  const name = element('label', 'Installer path');
  const exe = element('input');
  exe.required = true;
  exe.placeholder = 'redist/setup.exe';
  exe.value = data.exe;
  exe.addEventListener('input', updatePrerequisites);
  name.append(exe);
  block.append(name);
  const getOptions = argumentsEditor(block, data.args || [], updatePrerequisites);
  block.append(addButton('Remove installer', () => {
    entries.delete(block);
    block.remove();
    updatePrerequisites();
  }));
  rows.append(block);
  entries.set(block, () => ({exe: exe.value, args: getOptions()}));
  if (focus) { exe.focus(); updatePrerequisites(); }
}
JSON.parse(prereqInput.value).forEach(data => addPrerequisite(data, false));
prerequisites.append(addButton('Add installer', () => addPrerequisite({exe: ''}, true)));

const runtime = document.querySelector('#runtime');
const executable = document.querySelector('#game-exe');
const runtimeHint = document.querySelector('#runtime-hint');
function showLaunchMethod() {
  const standard = runtime.value === 'windows';
  executable.hidden = !standard;
  executable.querySelector('input').required = standard;
  runtimeHint.hidden = standard;
  runtimeHint.textContent = runtime.value === 'longshot'
    ? 'Use a folder with one supported .nup or .nx file, or one romfs/exefs dump. Longshot builds on each client.'
    : 'Use your Bloodborne CUSA03173 v1.09 game folder containing eboot.bin. The client installs Lantern Engine for its platform.';
}
runtime.addEventListener('change', showLaunchMethod);
showLaunchMethod();

const form = runtime.form;
const fields = form.elements;
const lookup = document.querySelector('#lookup');
const dialog = document.querySelector('#file-dialog');
const list = document.querySelector('#file-list');
const fileStatus = document.querySelector('#file-status');
const parent = document.querySelector('#parent');
const chooseFolder = document.querySelector('#choose-folder');
let currentPath = '';
let pinnedFolder = '';
let browseRequest = 0;

async function browse(path) {
  const requestId = ++browseRequest;
  currentPath = path;
  document.querySelector('#browser-path').textContent = [fields.root.selectedOptions[0].text, path].filter(Boolean).join(' / ');
  list.replaceChildren();
  parent.disabled = !path;
  chooseFolder.disabled = true;
  fileStatus.textContent = 'Loading…';
  try {
    const response = await fetch('/editor/files?' + new URLSearchParams({root: fields.root.value, path}));
    if (!response.ok) throw new Error();
    const entries = await response.json();
    if (requestId !== browseRequest) return;
    chooseFolder.disabled = !path;
    fileStatus.textContent = '';
    for (const entry of entries) {
      const full = [path, entry.name].filter(Boolean).join('/');
      if (entry.directory) {
        list.append(addButton('▸ ' + entry.name, () => browse(full)));
      } else if (runtime.value === 'windows' && path) {
        list.append(addButton(entry.name, () => {
          const base = pinnedFolder && (path === pinnedFolder || path.startsWith(pinnedFolder + '/')) ? pinnedFolder : path;
          fields.folder.value = base;
          fields.exe.value = full.slice(base.length + 1);
          suggestTitle(base);
          dialog.close();
        }));
      }
    }
    if (!list.children.length) fileStatus.textContent = 'No matching files or folders here.';
  } catch {
    if (requestId === browseRequest) fileStatus.textContent = 'Cannot read this folder. Check its permissions or go up one folder.';
  }
}
function suggestTitle(path) {
  const title = path.split('/').pop();
  if (!fields.name.value) fields.name.value = title;
  if (!lookup.value) lookup.value = title;
  updateGridLink();
}
document.querySelector('#browse').onclick = () => {
  pinnedFolder = fields.folder.value;
  dialog.showModal();
  browse(pinnedFolder);
};
document.querySelector('#close-files').onclick = () => dialog.close();
parent.onclick = () => browse(currentPath.split('/').slice(0, -1).join('/'));
chooseFolder.onclick = () => {
  if (fields.folder.value !== currentPath) fields.exe.value = '';
  fields.folder.value = pinnedFolder = currentPath;
  suggestTitle(currentPath);
  if (runtime.value === 'windows') fileStatus.textContent = 'Game folder selected. Choose the executable here or in a subfolder.';
  else dialog.close();
};
fields.root.onchange = () => { fields.folder.value = ''; fields.exe.value = ''; };
const matches = document.querySelector('#matches');
const preview = document.querySelector('#art-preview');
const clearArt = document.querySelector('#clear-art');
const publish = document.querySelector('#publish');
let lookupRequest = 0;
function isGameLink() {
  return /^(?:https?:\/\/|(?:www\.)?(?:steamdb\.info|steamgriddb\.com|store\.steampowered\.com)\/)/i.test(lookup.value.trim());
}
function updateGridLink() {
  const term = lookup.value.trim();
  document.querySelector('#grid-search').href = term && !term.includes('://')
    ? 'https://www.steamgriddb.com/search/grids?term=' + encodeURIComponent(term)
    : 'https://www.steamgriddb.com/';
}
lookup.addEventListener('input', event => {
  ++lookupRequest;
  publish.disabled = false;
  matches.replaceChildren();
  updateGridLink();
  if (event.inputType === 'insertFromPaste' && isGameLink()) searchGames();
});
clearArt.onclick = () => {
  ++lookupRequest;
  publish.disabled = false;
  fields.selection.value = '';
  preview.textContent = 'Select a search result to import the original Steam artwork.';
  matches.replaceChildren();
  clearArt.hidden = true;
};
async function selectGame(item) {
  const id = ++lookupRequest;
  publish.disabled = true;
  matches.textContent = 'Fetching original Steam artwork…';
  try {
    const response = await fetch('/editor/import/' + item.id, {method: 'POST', body: new URLSearchParams({csrf: fields.csrf.value})});
    const game = await response.json();
    if (!response.ok) throw new Error(game.error);
    if (id !== lookupRequest) return;
    fields.name.value = game.name;
    fields.description.value = game.description;
    fields.selection.value = game.selection;
    const slots = Object.entries(game.art);
    preview.replaceChildren(element('p', slots.length ? 'Original Steam artwork · App ' + game.id : 'No original artwork available. Title artwork will be used.'));
    for (const [slot, file] of slots) {
      const image = element('img');
      image.src = '/editor/art/' + file;
      image.alt = image.title = slot;
      preview.append(image);
    }
    clearArt.hidden = false;
    matches.textContent = slots.length
      ? game.name + ' · Imported ' + slots.map(([slot]) => slot).join(', ') + '.'
      : game.name + ' · No original assets were available. Publish to use generated title artwork.';
  } catch (error) {
    if (id === lookupRequest) matches.textContent = error.message || 'Lookup failed. Try again.';
  } finally {
    if (id === lookupRequest) publish.disabled = false;
  }
}
async function searchGames() {
  const id = ++lookupRequest;
  const direct = isGameLink();
  publish.disabled = direct;
  matches.textContent = direct ? 'Looking up game link…' : 'Searching…';
  try {
    const response = await fetch('/editor/search?' + new URLSearchParams({q: lookup.value}));
    const items = await response.json();
    if (!response.ok) throw new Error(items.error);
    if (id !== lookupRequest) return;
    matches.replaceChildren();
    if (direct && items.length === 1) return selectGame(items[0]);
    for (const item of items) matches.append(addButton(item.name + ' · ' + item.id, () => selectGame(item)));
    if (!items.length) matches.textContent = 'No Steam releases found. Try another title or enter the details below.';
  } catch (error) {
    if (id === lookupRequest) matches.textContent = error.message || 'Search failed. Try again.';
  } finally {
    if (id === lookupRequest) publish.disabled = false;
  }
}
document.querySelector('#search').onclick = searchGames;
lookup.addEventListener('keydown', event => {
  if (event.key === 'Enter') { event.preventDefault(); searchGames(); }
});

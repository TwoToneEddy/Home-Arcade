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

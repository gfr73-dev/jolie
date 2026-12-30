document.querySelectorAll('[data-assistant-picker]').forEach((picker, pickerIndex) => {
  const manager = document.getElementById(picker.dataset.managerId);
  const button = picker.querySelector('[data-picker-button]');
  const options = picker.querySelector('[data-picker-options]');
  const warning = picker.querySelector('[data-picker-warning]');
  const form = picker.dataset.formId ? document.getElementById(picker.dataset.formId) : picker.closest('form');
  const saved = JSON.parse(picker.dataset.selected || '[]');
  const initialManager = manager.value;
  const selections = new Map([[initialManager, new Set(saved.map(email => email.toLowerCase()))]]);
  let previousManager = initialManager;

  function updateSummary() {
    const total = options.querySelectorAll('input').length;
    const selected = options.querySelectorAll('input:checked').length;
    button.textContent = total ? `${selected} de ${total} selecionados` : 'Sem assistentes associados';
    button.disabled = !total;
    warning.hidden = selected > 0;
    warning.textContent = total ? 'Selecione pelo menos um assistente comercial.' : 'Este gestor não tem assistentes comerciais associados.';
  }

  function render() {
    options.replaceChildren();
    const configured = (manager.selectedOptions[0]?.dataset.assistants || '').split(/[;,]/).map(value => value.trim()).filter(Boolean);
    const addresses = manager.value === initialManager ? [...configured, ...saved] : configured;
    const seen = new Set();
    addresses.forEach((email, index) => {
      const key = email.toLowerCase();
      if (seen.has(key)) return;
      seen.add(key);
      const row = document.createElement('div');
      row.className = 'form-check';
      const input = document.createElement('input');
      input.type = 'checkbox'; input.className = 'form-check-input'; input.name = 'account_assist';
      input.value = email; input.id = `assistant-${pickerIndex}-${index}`;
      if (picker.dataset.formId) input.setAttribute('form', picker.dataset.formId);
      input.checked = selections.has(manager.value) ? selections.get(manager.value).has(key) : true;
      input.addEventListener('change', updateSummary);
      const label = document.createElement('label');
      label.className = 'form-check-label text-break'; label.htmlFor = input.id; label.textContent = email;
      row.append(input, label); options.append(row);
    });
    updateSummary();
  }

  manager.addEventListener('change', () => {
    selections.set(previousManager, new Set([...options.querySelectorAll('input:checked')].map(input => input.value.toLowerCase())));
    previousManager = manager.value;
    render();
  });
  form.addEventListener('submit', event => {
    if (!options.querySelector('input:checked')) {
      event.preventDefault();
      warning.hidden = false;
      if (!button.disabled) button.focus();
    }
  });
  render();
});

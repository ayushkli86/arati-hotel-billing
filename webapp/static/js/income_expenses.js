(() => {
  'use strict';

  const configNode = document.getElementById('xp-config');
  if (!configNode) return;

  const cfg = JSON.parse(configNode.textContent || '{}');
  const kinds = ['income', 'expenses'];
  const canWrite = cfg.canWrite === true;
  const clone = (value) => JSON.parse(JSON.stringify(value || []));
  const num = (value) => {
    const parsed = Number(String(value ?? '').replace(/,/g, '').trim());
    return Number.isFinite(parsed) ? parsed : 0;
  };
  const round = (value) => Math.round((num(value) + Number.EPSILON) * 100) / 100;
  const money = (value) => round(value).toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  const fmt = (value) => money(value);
  const editIcon = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4l11-11-4-4L4 16v4Z"></path><path d="m13.5 6.5 4 4"></path></svg>';
  const trashIcon = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"></path></svg>';

  let selectedDate = cfg.businessDate || '';
  let tempId = -1;
  let dirty = false;
  let submitting = false;

  const state = {
    income: clone(cfg.incomeRows).map((row) => {
      const manual = Boolean(row.manual);
      const custom = Boolean(row.custom);
      return {
        id: Number(row.id) || 0,
        business_date: row.business_date || selectedDate,
        description: String(row.description || ''),
        amount: num(row.amount),
        remarks: String(row.remarks || ''),
        manual,
        custom,
        locked: !manual && !custom,
      };
    }),
    expenses: clone(cfg.expenseRows).map((row) => ({
      id: Number(row.id) || 0,
      business_date: row.business_date || selectedDate,
      categoryId: Number(row.category_id) || 0,
      category: String(row.category || ''),
      description: String(row.description || ''),
      amount: num(row.amount),
      paymentMethod: String(row.payment_method || 'Cash'),
      vendor: String(row.vendor || ''),
      remarks: String(row.remarks || ''),
      referenceNo: String(row.reference_no || ''),
      custom: false,
      locked: false,
    })),
  };
  const baseline = clone(state);

  const grid = (kind) => document.getElementById(`${kind === 'expenses' ? 'expense' : 'income'}-table`);
  const body = (kind) => grid(kind)?.querySelector('.grid-body');

  function shiftDate(value, days) {
    const parts = String(value || '').split('-').map(Number);
    if (parts.length !== 3 || parts.some((part) => !Number.isFinite(part))) return '';
    const date = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
    date.setUTCDate(date.getUTCDate() + days);
    return date.toISOString().slice(0, 10);
  }

  function rowEditable(kind, row) {
    return canWrite && !row.locked;
  }

  function activeCategoryId() {
    const active = (cfg.categories || []).find((category) => category.active);
    return active ? Number(active.id) : 0;
  }

  function esc(value) {
    return String(value ?? '')
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;');
  }

  function toast(message, type = 'success') {
    if (typeof window.showToast === 'function') {
      window.showToast(message, type === 'warn' ? 'warning' : type);
      return;
    }
    const region = document.getElementById('xp-toast-region');
    if (!region) return;
    const node = document.createElement('div');
    node.className = `toast ${type}`;
    node.textContent = message;
    region.appendChild(node);
    window.setTimeout(() => node.remove(), 3600);
  }
  function log(action, detail = {}) {
    console.info(`[income-expenses] ${action}`, detail);
  }
  function setBusy(busy) {
    document.querySelectorAll(
      '#save-btn, #reset-btn, #print-btn, #prev-day-btn, #next-day-btn, .quick-add button, .edit-row, .delete-row'
    ).forEach((button) => { button.disabled = busy || (button.matches('#save-btn, .quick-add button, .edit-row, .delete-row') && !canWrite); });
  }

  function totalFor(kind) {
    let total = num(kind === 'income' ? cfg.incomeTotal : cfg.expenseTotal);
    const original = baseline[kind];
    state[kind].forEach((row) => {
      if (row.custom) {
        total += num(row.amount);
        return;
      }
      if (kind === 'income' && !row.manual) return;
      const before = original.find((item) => Number(item.id) === Number(row.id));
      total += num(row.amount) - (before ? num(before.amount) : 0);
    });
    return round(total);
  }

  function renderFooter(kind) {
    const node = grid(kind)?.querySelector('.total-amount');
    if (node) node.textContent = money(totalFor(kind));
  }

  function makeInput(className, field, value, options = {}) {
    const input = document.createElement('input');
    input.className = `cell-input ${className}`;
    input.type = 'text';
    input.value = value ?? '';
    input.dataset.field = field;
    if (options.aria) input.setAttribute('aria-label', options.aria);
    if (options.list) input.setAttribute('list', options.list);
    input.readOnly = Boolean(options.readonly);
    input.disabled = !canWrite;
    return input;
  }

  function makeActionCell(kind, index, editable) {
    const cell = document.createElement('div');
    cell.className = 'grid-cell action-cell';

    const editButton = document.createElement('button');
    editButton.type = 'button';
    editButton.className = 'edit-row';
    editButton.innerHTML = editIcon;
    editButton.disabled = !editable;
    editButton.setAttribute('aria-label', `Edit ${kind} row ${index + 1}`);
    editButton.addEventListener('click', () => {
      log('edit row', { kind, index });
      toast(`Editing ${kind} row ${index + 1}.`, 'info');
      const input = body(kind)?.querySelector(`[data-index="${index}"] .description-input`);
      input?.focus();
      input?.select();
    });

    const deleteButton = document.createElement('button');
    deleteButton.type = 'button';
    deleteButton.className = 'delete-row';
    deleteButton.innerHTML = trashIcon;
    deleteButton.disabled = !editable;
    deleteButton.setAttribute('aria-label', `Delete ${kind} row ${index + 1}`);

    cell.appendChild(editButton);
    cell.appendChild(deleteButton);
    return cell;
  }

  function renderTable(kind) {
    const host = body(kind);
    if (!host) return;
    host.innerHTML = '';

    if (!state[kind].length) {
      const empty = document.createElement('div');
      empty.className = 'grid-row empty-state';
      const cell = document.createElement('div');
      cell.className = 'grid-cell';
      cell.textContent = 'No entries yet. Add your first item below.';
      empty.appendChild(cell);
      host.appendChild(empty);
      renderFooter(kind);
      return;
    }

    state[kind].forEach((row, index) => {
      const editable = rowEditable(kind, row);
      const line = document.createElement('div');
      line.className = 'grid-row data-row';
      line.dataset.index = String(index);
      if (row.id > 0) line.dataset.id = String(row.id);
      line.setAttribute('role', 'row');

      const indexCell = document.createElement('div');
      indexCell.className = 'grid-cell index-cell';
      indexCell.textContent = String(index + 1);
      indexCell.setAttribute('role', 'cell');
      line.appendChild(indexCell);

      const descriptionCell = document.createElement('div');
      descriptionCell.className = 'grid-cell description-cell';
      descriptionCell.appendChild(makeInput('description-input', 'description', row.description || row.category, {
        aria: `${kind} row ${index + 1} description`,
        list: editable ? `${kind === 'income' ? 'income' : 'expense'}-suggestions` : '',
        readonly: !editable,
      }));
      line.appendChild(descriptionCell);

      const amountCell = document.createElement('div');
      amountCell.className = 'grid-cell amount-cell';
      amountCell.appendChild(makeInput('amount-input', 'amount', fmt(row.amount), {
        aria: `${kind} row ${index + 1} amount`,
        readonly: !editable,
      }));
      line.appendChild(amountCell);

      const remarksCell = document.createElement('div');
      remarksCell.className = 'grid-cell remarks-cell';
      remarksCell.appendChild(makeInput('remarks-input', 'remarks', row.remarks, {
        aria: `${kind} row ${index + 1} remarks`,
        readonly: !editable,
      }));
      line.appendChild(remarksCell);

      line.appendChild(makeActionCell(kind, index, editable));
      host.appendChild(line);
    });

    renderFooter(kind);
  }

  function renderAll() {
    kinds.forEach(renderTable);
  }

  function focusCell(kind, index, selector) {
    const input = body(kind)?.querySelector(`[data-index="${index}"] ${selector}`);
    if (input) {
      input.focus();
      input.select();
    }
  }

  function findRow(kind, event) {
    const line = event.target.closest('[data-index]');
    if (!line) return null;
    const row = state[kind][Number(line.dataset.index)];
    return row ? { row, line } : null;
  }

  function addRow(kind, options = {}) {
    if (!canWrite) return;
    log('add row', { kind });
    toast(`${kind === 'income' ? 'Income' : 'Expense'} row added. Save the ledger to keep it.`, 'info');
    const common = {
      id: tempId--,
      business_date: selectedDate,
      description: '',
      amount: 0,
      remarks: '',
      custom: true,
      locked: false,
    };
    if (kind === 'income') {
      state.income.push(Object.assign({ manual: true }, common));
    } else {
      state.expenses.push(Object.assign({
        categoryId: activeCategoryId(),
        category: '',
        paymentMethod: 'Cash',
        vendor: '',
        referenceNo: '',
      }, common));
    }
    dirty = true;
    renderTable(kind);
    const index = state[kind].length - 1;
    focusCell(kind, index, options.focusDescription ? '.description-input' : '.amount-input');
  }

  function submitPost(action, fields) {
    if (submitting) return;
    submitting = true;
    setBusy(true);
    log('submit post', { action });
    dirty = false;
    const form = document.createElement('form');
    form.method = 'post';
    form.action = action;
    fields.forEach(([name, value]) => {
      const input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = value;
      form.appendChild(input);
    });
    document.body.appendChild(form);
    form.submit();
  }

  function deleteRow(kind, index) {
    const row = state[kind][index];
    if (!row || !rowEditable(kind, row)) return;
    const label = kind === 'income' ? 'income row' : 'expense';
    if (!window.confirm(`Delete this ${label}?`)) return;
    log('delete row confirmed', { kind, index, id: row.id });
    toast(`Deleting ${label}...`, 'info');

    if (row.id > 0) {
      submitPost(
        kind === 'income' ? '/income-expenses/income/delete' : '/income-expenses/expenses/delete',
        [
          ['csrf_token', cfg.csrfToken || ''],
          ['business_date', selectedDate],
          [kind === 'income' ? 'income_id' : 'expense_id', String(row.id)],
        ],
      );
      return;
    }

    state[kind].splice(index, 1);
    dirty = true;
    renderTable(kind);
  }

  function readSuggestions() {
    try {
      const parsed = JSON.parse(localStorage.getItem('aarati-income-expenses:v1:suggestions') || '[]');
      return Array.isArray(parsed) ? parsed : [];
    } catch (error) {
      return [];
    }
  }

  function rememberSuggestion(description) {
    const clean = String(description || '').trim();
    if (!clean) return;
    const saved = readSuggestions();
    const index = saved.findIndex((item) => String(item).toLowerCase() === clean.toLowerCase());
    if (index >= 0) saved.splice(index, 1);
    saved.unshift(clean);
    try {
      localStorage.setItem('aarati-income-expenses:v1:suggestions', JSON.stringify(saved.slice(0, 40)));
    } catch (error) {
      return;
    }
    renderSuggestions();
  }

  function renderSuggestions() {
    const incomeList = document.getElementById('income-suggestions');
    const expenseList = document.getElementById('expense-suggestions');
    const saved = readSuggestions();
    const expenseNames = [
      ...(cfg.categories || []).map((category) => category.name),
      ...state.expenses.map((row) => row.description || row.category),
      ...saved,
    ];
    if (incomeList) {
      incomeList.innerHTML = [...new Set([...state.income.map((row) => row.description), ...saved])]
        .filter(Boolean)
        .map((name) => `<option value="${esc(name)}"></option>`)
        .join('');
    }
    if (expenseList) {
      expenseList.innerHTML = [...new Set(expenseNames)]
        .filter(Boolean)
        .map((name) => `<option value="${esc(name)}"></option>`)
        .join('');
    }
  }

  kinds.forEach((kind) => {
    const host = body(kind);
    if (!host) return;

    host.addEventListener('input', (event) => {
      const input = event.target.closest('[data-field]');
      const found = input && findRow(kind, input);
      if (!found || !rowEditable(kind, found.row)) return;
      const field = input.dataset.field;
      if (field === 'amount') found.row.amount = num(input.value);
      else found.row[field] = input.value;
      dirty = true;
      renderFooter(kind);
    });

    host.addEventListener('focusin', (event) => {
      if (event.target.matches('.cell-input')) event.target.select();
    });

    host.addEventListener('focusout', (event) => {
      if (!event.target.matches('.amount-input')) return;
      const found = findRow(kind, event);
      if (found) event.target.value = fmt(found.row.amount);
    });

    host.addEventListener('keydown', (event) => {
      const found = findRow(kind, event);
      if (!found || !rowEditable(kind, found.row)) return;

      if (event.ctrlKey && event.key === 'Enter') {
        event.preventDefault();
        addRow(kind, { focusDescription: true });
        return;
      }

      if (event.ctrlKey && event.key === 'Delete' && found.row.custom) {
        event.preventDefault();
        deleteRow(kind, Number(found.line.dataset.index));
        return;
      }

      const index = Number(found.line.dataset.index);
      if (event.key === 'Enter' && event.target.matches('.description-input')) {
        event.preventDefault();
        focusCell(kind, index, '.amount-input');
        return;
      }
      if (!event.target.matches('.amount-input')) return;

      if (event.key === 'Enter') {
        event.preventDefault();
        if (index === state[kind].length - 1) addRow(kind);
        else focusCell(kind, index + 1, '.amount-input');
      } else if (event.key === 'ArrowDown') {
        event.preventDefault();
        if (index < state[kind].length - 1) focusCell(kind, index + 1, '.amount-input');
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        if (index > 0) focusCell(kind, index - 1, '.amount-input');
      } else if (event.key === 'Tab' && !event.shiftKey) {
        event.preventDefault();
        if (index === state[kind].length - 1) addRow(kind);
        else focusCell(kind, index + 1, '.amount-input');
      }
    });

    host.addEventListener('click', (event) => {
      const button = event.target.closest('.delete-row');
      if (!button) return;
      const found = findRow(kind, event);
      if (found) deleteRow(kind, Number(found.line.dataset.index));
    });
  });

  document.querySelectorAll('.quick-add').forEach((form) => {
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (!canWrite) return;
      const kind = form.dataset.kind;
      log('quick add', { kind });
      const descriptionInput = form.querySelector('.qa-desc');
      const amountInput = form.querySelector('.qa-amount');
      const remarksInput = form.querySelector('.qa-remarks');
      const description = descriptionInput.value.trim();
      const amount = num(amountInput.value);
      if (!description) {
        descriptionInput.focus();
        return;
      }
      if (amount <= 0) {
        amountInput.focus();
        return;
      }

      const common = {
        id: tempId--,
        business_date: selectedDate,
        description,
        amount: round(amount),
        remarks: remarksInput.value,
        custom: true,
        locked: false,
      };
      if (kind === 'income') {
        state.income.push(Object.assign({ manual: true }, common));
      } else {
        state.expenses.push(Object.assign({
          categoryId: activeCategoryId(),
          category: '',
          paymentMethod: 'Cash',
          vendor: '',
          referenceNo: '',
        }, common));
      }
      rememberSuggestion(description);
      dirty = true;
      form.reset();
      renderTable(kind);
      toast(`${kind === 'income' ? 'Income' : 'Expense'} row added. Save the ledger to keep it.`, 'info');
      descriptionInput.focus();
    });
  });

  function serializeIncome() {
    return state.income
      .filter((row) => rowEditable('income', row))
      .map((row) => ({
        id: row.custom ? 0 : row.id,
        business_date: selectedDate,
        description: String(row.description || '').trim() || 'Other Income',
        amount: num(row.amount),
        remarks: String(row.remarks || ''),
      }))
      .filter((row) => row.amount > 0);
  }

  function serializeExpenses() {
    return state.expenses
      .filter((row) => num(row.amount) > 0 || String(row.description || '').trim())
      .map((row) => ({
        id: row.custom ? 0 : row.id,
        business_date: selectedDate,
        category_id: Number(row.categoryId) || activeCategoryId(),
        description: String(row.description || row.category || '').trim(),
        amount: num(row.amount),
        payment_method: row.paymentMethod || 'Cash',
        vendor: row.vendor || '',
        remarks: row.remarks || '',
        reference_no: row.referenceNo || '',
      }))
      .filter((row) => row.amount > 0);
  }

  function save() {
    if (!canWrite || submitting) return;
    const form = document.getElementById('xp-save-form');
    if (!form) return;
    submitting = true;
    setBusy(true);
    log('save ledger', { date: selectedDate, rows: {
      income: state.income.length, expenses: state.expenses.length,
    } });
    toast('Saving the ledger...', 'info');
    const dateInput = form.querySelector('input[name="business_date"]');
    if (dateInput) dateInput.value = selectedDate;
    document.getElementById('xp-income-rows-json').value = JSON.stringify(serializeIncome());
    document.getElementById('xp-expense-rows-json').value = JSON.stringify(serializeExpenses());
    dirty = false;
    form.submit();
  }

  function resetSheet() {
    log('reset button clicked');
    if (dirty && !window.confirm('Discard unsaved changes and restore the saved ledger?')) return;
    kinds.forEach((kind) => { state[kind] = clone(baseline[kind]); });
    dirty = false;
    renderAll();
    toast('Saved ledger restored.', 'warn');
  }

  function changeDate(next) {
    if (!next || next === selectedDate) return;
    const picker = document.getElementById('business-date');
    if (dirty && !window.confirm('Discard unsaved changes and change the date?')) {
      if (picker) picker.value = selectedDate;
      return;
    }
    log('change date', { from: selectedDate, to: next });
    toast(`Loading ${next}...`, 'info');
    setBusy(true);
    dirty = false;
    selectedDate = next;
    window.location.href = `/income-expenses?date=${encodeURIComponent(next)}`;
  }

  document.getElementById('save-btn')?.addEventListener('click', () => {
    log('save button clicked');
    save();
  });
  document.getElementById('reset-btn')?.addEventListener('click', resetSheet);
  document.getElementById('print-btn')?.addEventListener('click', () => {
    log('print button clicked');
    toast('Opening the print dialog.', 'info');
    window.print();
  });

  document.getElementById('business-date')?.addEventListener('change', (event) => {
    changeDate(event.target.value);
  });
  document.getElementById('prev-day-btn')?.addEventListener('click', () => {
    changeDate(shiftDate(selectedDate, -1));
  });
  document.getElementById('next-day-btn')?.addEventListener('click', () => {
    changeDate(shiftDate(selectedDate, 1));
  });

  document.addEventListener('keydown', (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
      event.preventDefault();
      save();
    }
  });

  renderAll();
  renderSuggestions();
})();

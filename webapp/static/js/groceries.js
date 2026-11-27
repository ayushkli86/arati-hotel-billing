(() => {
  'use strict';

  const configNode = document.getElementById('gr-config');
  if (!configNode) return;

  const cfg = JSON.parse(configNode.textContent || '{}');
  const kinds = ['grocery', 'salary', 'bank'];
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
  const log = (action, detail = {}) => console.info(`[groceries] ${action}`, detail);
  const notify = (message, type = 'info') => {
    if (typeof window.showToast === 'function') window.showToast(message, type);
  };
  const editableButtons = () => document.querySelectorAll(
    '#save-btn, .quick-add button, .edit-row, .delete-row'
  );
  const setBusy = (busy) => {
    document.querySelectorAll(
      '#save-btn, #reset-btn, #print-btn, #prev-day-btn, #next-day-btn, .quick-add button, .edit-row, .delete-row'
    ).forEach((button) => { button.disabled = busy || (button.matches('#save-btn, .quick-add button, .edit-row, .delete-row') && !canWrite); });
  };
  const editIcon = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4l11-11-4-4L4 16v4Z"></path><path d="m13.5 6.5 4 4"></path></svg>';
  const trashIcon = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"></path></svg>';

  let selectedDate = cfg.businessDate || '';
  let tempId = -1;
  let dirty = false;
  let submitting = false;

  const state = {
    grocery: clone(cfg.groceryRows).map((row) => ({
      id: Number(row.id || 0),
      business_date: row.business_date || selectedDate,
      description: row.description || '',
      amount: num(row.amount),
      remarks: row.remarks || '',
    })),
    salary: clone(cfg.salaryRows).map((row) => ({
      id: Number(row.id || 0),
      business_date: row.business_date || selectedDate,
      description: row.description || '',
      amount: num(row.amount),
      remarks: row.remarks || '',
    })),
    bank: clone(cfg.bankRows).map((row) => ({
      id: Number(row.id || 0),
      business_date: row.business_date || selectedDate,
      description: row.description || '',
      debit: num(row.debit),
      credit: num(row.credit),
      balance: num(row.balance),
      remarks: row.remarks || '',
    })),
  };
  const baseline = clone(state);

  const grid = (kind) => document.getElementById(`${kind}-table`);
  const body = (kind) => grid(kind)?.querySelector('.grid-body');

  function shiftDate(value, days) {
    const parts = String(value || '').split('-').map(Number);
    if (parts.length !== 3 || parts.some((part) => !Number.isFinite(part))) return '';
    const date = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
    date.setUTCDate(date.getUTCDate() + days);
    return date.toISOString().slice(0, 10);
  }

  function recomputeBank() {
    let running = num(cfg.bankOpening);
    state.bank.forEach((row) => {
      running = round(running + num(row.credit) - num(row.debit));
      row.balance = running;
    });
    return running;
  }

  function makeInput(className, field, value, options = {}) {
    const input = document.createElement('input');
    input.className = `cell-input ${className}`;
    input.type = 'text';
    input.value = value ?? '';
    input.dataset.field = field;
    if (options.aria) input.setAttribute('aria-label', options.aria);
    if (options.readonly) input.readOnly = true;
    input.disabled = !canWrite;
    return input;
  }

  function totalOf(kind, field) {
    return round(state[kind].reduce((sum, row) => sum + num(row[field]), 0));
  }

  function updateChips() {
    const opening = document.getElementById('opening-value');
    const closing = document.getElementById('closing-value');
    if (opening) opening.textContent = `NPR ${money(cfg.bankOpening)}`;
    if (closing) closing.textContent = `NPR ${money(recomputeBank())}`;
    const addDate = document.getElementById('bank-add-date');
    if (addDate) addDate.textContent = selectedDate;
  }

  function renderFooter(kind) {
    const table = grid(kind);
    if (!table) return;
    if (kind === 'bank') {
      const debit = table.querySelector('.total-debit');
      const credit = table.querySelector('.total-credit');
      const closing = table.querySelector('.total-closing');
      if (debit) debit.textContent = money(totalOf('bank', 'debit'));
      if (credit) credit.textContent = money(totalOf('bank', 'credit'));
      if (closing) closing.textContent = money(recomputeBank());
    } else {
      const amount = table.querySelector('.total-amount');
      if (amount) amount.textContent = money(totalOf(kind, 'amount'));
    }
  }

  function makeActionCell(kind, index) {
    const cell = document.createElement('div');
    cell.className = 'grid-cell action-cell';

    const editButton = document.createElement('button');
    editButton.type = 'button';
    editButton.className = 'edit-row';
    editButton.innerHTML = editIcon;
    editButton.disabled = !canWrite;
    editButton.setAttribute('aria-label', `Edit ${kind} row ${index + 1}`);
    editButton.addEventListener('click', () => {
      log('edit row', { kind, index });
      notify(`Editing ${kind} row ${index + 1}.`, 'info');
      const input = body(kind)?.querySelector(`[data-index="${index}"] .description-input`);
      input?.focus();
      input?.select();
    });

    const deleteButton = document.createElement('button');
    deleteButton.type = 'button';
    deleteButton.className = 'delete-row';
    deleteButton.innerHTML = trashIcon;
    deleteButton.disabled = !canWrite;
    deleteButton.setAttribute('aria-label', `Delete ${kind} row ${index + 1}`);
    deleteButton.addEventListener('click', () => {
      log('delete row click', { kind, index });
      removeRow(kind, index);
    });

    cell.appendChild(editButton);
    cell.appendChild(deleteButton);
    return cell;
  }

  function renderTable(kind) {
    const host = body(kind);
    if (!host) return;
    if (kind === 'bank') recomputeBank();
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

      if (kind === 'bank') {
        const dateCell = document.createElement('div');
        dateCell.className = 'grid-cell date-cell';
        dateCell.textContent = row.business_date || selectedDate;
        dateCell.setAttribute('role', 'cell');
        line.appendChild(dateCell);
      }

      const descriptionCell = document.createElement('div');
      descriptionCell.className = 'grid-cell description-cell';
      descriptionCell.appendChild(makeInput('description-input', 'description', row.description, {
        aria: `${kind} row ${index + 1} description`,
      }));
      line.appendChild(descriptionCell);

      if (kind === 'bank') {
        [['debit', 'Debit'], ['credit', 'Credit'], ['balance', 'Balance']].forEach(([field, label]) => {
          const cell = document.createElement('div');
          cell.className = 'grid-cell amount-cell';
          cell.appendChild(makeInput('amount-input', field, fmt(row[field]), {
            aria: `Bank row ${index + 1} ${label.toLowerCase()}`,
            readonly: field === 'balance',
          }));
          line.appendChild(cell);
        });
      } else {
        const amountCell = document.createElement('div');
        amountCell.className = 'grid-cell amount-cell';
        amountCell.appendChild(makeInput('amount-input', 'amount', fmt(row.amount), {
          aria: `${kind} row ${index + 1} amount`,
        }));
        line.appendChild(amountCell);
      }

      const remarksCell = document.createElement('div');
      remarksCell.className = 'grid-cell remarks-cell';
      remarksCell.appendChild(makeInput('remarks-input', 'remarks', row.remarks, {
        aria: `${kind} row ${index + 1} remarks`,
      }));
      line.appendChild(remarksCell);

      line.appendChild(makeActionCell(kind, index));
      host.appendChild(line);
    });

    renderFooter(kind);
  }

  function renderAll() {
    kinds.forEach(renderTable);
    updateChips();
  }

  function refreshAfterEdit(kind) {
    if (kind === 'bank') {
      recomputeBank();
      body('bank')?.querySelectorAll('[data-index]').forEach((line) => {
        const index = Number(line.dataset.index);
        const balance = line.querySelector('[data-field="balance"]');
        if (balance && state.bank[index]) balance.value = fmt(state.bank[index].balance);
      });
    }
    renderFooter(kind);
    updateChips();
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

  function removeRow(kind, index) {
    const row = state[kind][index];
    if (!row) return;
    if (!window.confirm('Delete this row?')) return;
    log('delete row confirmed', { kind, index, id: row.id });
    notify('Deleting row...', 'warning');
    if (row.id > 0) {
      submitPost('/groceries/delete', [
        ['csrf_token', cfg.csrfToken || ''],
        ['business_date', selectedDate],
        ['kind', kind],
        ['row_id', String(row.id)],
      ]);
      return;
    }
    state[kind].splice(index, 1);
    dirty = true;
    renderTable(kind);
    renderFooter(kind);
    updateChips();
  }

  function buildPayload(kind) {
    return state[kind].map((row) => {
      const base = {
        id: row.id > 0 ? row.id : 0,
        business_date: selectedDate,
        description: row.description,
        remarks: row.remarks,
      };
      if (kind === 'bank') {
        base.debit = num(row.debit);
        base.credit = num(row.credit);
      } else {
        base.amount = num(row.amount);
      }
      return base;
    });
  }

  function save() {
    if (!canWrite || submitting) return;
    submitting = true;
    setBusy(true);
    log('save sheet', { date: selectedDate, rows: {
      grocery: state.grocery.length, salary: state.salary.length, bank: state.bank.length,
    } });
    notify('Saving the daily sheet...', 'info');
    const dateInput = document.querySelector('#gr-save-form input[name="business_date"]');
    if (dateInput) dateInput.value = selectedDate;
    document.getElementById('gr-grocery-rows-json').value = JSON.stringify(buildPayload('grocery'));
    document.getElementById('gr-salary-rows-json').value = JSON.stringify(buildPayload('salary'));
    document.getElementById('gr-bank-rows-json').value = JSON.stringify(buildPayload('bank'));
    dirty = false;
    document.getElementById('gr-save-form').submit();
  }

  function changeDate(next) {
    if (!next || next === selectedDate) return;
    const picker = document.getElementById('business-date');
    if (dirty && !window.confirm('Discard unsaved changes and change the date?')) {
      if (picker) picker.value = selectedDate;
      return;
    }
    log('change date', { from: selectedDate, to: next });
    notify(`Loading ${next}...`, 'info');
    setBusy(true);
    dirty = false;
    selectedDate = next;
    window.location.href = `/groceries?date=${encodeURIComponent(next)}`;
  }

  kinds.forEach((kind) => {
    const host = body(kind);
    if (!host) return;
    host.addEventListener('input', (event) => {
      const input = event.target.closest('[data-field]');
      const line = input && input.closest('[data-index]');
      if (!line) return;
      const row = state[kind][Number(line.dataset.index)];
      if (!row || (row.balance !== undefined && input.dataset.field === 'balance')) return;
      row[input.dataset.field] = input.value;
      dirty = true;
      refreshAfterEdit(kind);
    });
  });

  document.querySelectorAll('.quick-add').forEach((form) => {
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (!canWrite) return;
      const kind = form.dataset.kind;
      log('quick add', { kind });
      const description = form.querySelector('.qa-desc').value.trim();
      if (!description && kind !== 'bank') {
        form.querySelector('.qa-desc').focus();
        return;
      }
      let row;
      if (kind === 'bank') {
        const debit = num(form.querySelector('.qa-debit').value);
        const credit = num(form.querySelector('.qa-credit').value);
        if (debit <= 0 && credit <= 0) {
          form.querySelector('.qa-debit').focus();
          return;
        }
        row = {
          id: tempId--,
          business_date: selectedDate,
          description: description || 'Bank transaction',
          debit: round(debit),
          credit: round(credit),
          balance: 0,
          remarks: form.querySelector('.qa-remarks').value,
        };
      } else {
        const amount = num(form.querySelector('.qa-amount').value);
        if (amount <= 0) {
          form.querySelector('.qa-amount').focus();
          return;
        }
        row = {
          id: tempId--,
          business_date: selectedDate,
          description,
          amount: round(amount),
          remarks: form.querySelector('.qa-remarks').value,
        };
      }
      state[kind].push(row);
      form.reset();
      dirty = true;
      renderTable(kind);
      renderFooter(kind);
      updateChips();
      notify(`${kind[0].toUpperCase()}${kind.slice(1)} row added. Save the sheet to keep it.`, 'info');
      form.querySelector('.qa-desc').focus();
    });
  });

  document.getElementById('save-btn')?.addEventListener('click', () => {
    log('save button clicked');
    save();
  });
  document.getElementById('print-btn')?.addEventListener('click', () => {
    log('print button clicked');
    notify('Opening the print dialog.', 'info');
    window.print();
  });
  document.getElementById('reset-btn')?.addEventListener('click', () => {
    log('reset button clicked');
    if (dirty && !window.confirm('Discard unsaved changes?')) return;
    kinds.forEach((kind) => { state[kind] = clone(baseline[kind]); });
    dirty = false;
    renderAll();
    notify('Unsaved changes reset.', 'info');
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
})();

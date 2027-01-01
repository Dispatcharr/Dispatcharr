import { useState } from 'react';
import { MantineProvider } from '@mantine/core';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { beforeEach, afterEach, expect, it, vi } from 'vitest';
import CustomTable from '../CustomTable';
import { useTable } from '../useTable';

const rows = [{ id: 41, name: 'First' }, { id: 72, name: 'Second' }];
const allIds = Array.from({ length: 1000 }, (_, index) => index + 1);
const responsive = { breakpoint: 500, primaryColumns: ['select', 'name'] };
const columns = [
  { id: 'select', size: 40 },
  { accessorKey: 'name', header: 'Name', cell: ({ getValue }) => getValue() },
  { id: 'note', header: 'Note', cell: ({ row }) => <input aria-label={`Note ${row.original.id}`} defaultValue="" /> },
];
const selection = vi.fn();
let measure;

function Consumer() {
  const [visibility, setVisibility] = useState({ note: true });
  const table = useTable({
    data: rows,
    columns,
    allRowIds: allIds,
    responsive,
    accessibleLabel: 'Contract fixture',
    onRowSelectionChange: selection,
    state: { columnVisibility: visibility },
  });
  return (
    <>
      <button onClick={() => setVisibility(({ note }) => ({ note: !note }))}>Toggle note column</button>
      <CustomTable table={table} />
    </>
  );
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  selection.mockClear();
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback) { measure = callback; }
    observe() {}
    disconnect() {}
  });
});
afterEach(() => vi.unstubAllGlobals());

it('uses caller selection scope, stable IDs and a single editable cell across layout changes', () => {
  render(<MantineProvider><Consumer /></MantineProvider>);
  const table = screen.getByRole('table', { name: 'Contract fixture' });
  const input = screen.getByRole('textbox', { name: 'Note 41' });
  fireEvent.change(input, { target: { value: 'one draft' } });
  input.focus();
  act(() => measure([{ contentRect: { width: 320 } }]));
  expect(table).toHaveAttribute('data-responsive', 'true');
  expect(screen.getByRole('textbox', { name: 'Note 41' })).toBe(input);
  expect(input).toHaveValue('one draft');
  expect(input).toHaveFocus();
  expect(table.querySelector('[data-row-id="41"]')).toHaveAttribute('data-details-open', 'true');
  fireEvent.click(screen.getByRole('checkbox', { name: 'Select all matching rows' }));
  expect(selection).toHaveBeenLastCalledWith(allIds);
  expect(table.querySelectorAll('.native-table-row')).toHaveLength(2);
  act(() => measure([{ contentRect: { width: 900 } }]));
  expect(table).not.toHaveAttribute('data-responsive');
  expect(screen.getByRole('textbox', { name: 'Note 41' })).toBe(input);
});

it('reacts to actual user column visibility without persisting viewport accommodations', () => {
  render(<MantineProvider><Consumer /></MantineProvider>);
  const button = screen.getByRole('button', { name: 'Toggle note column' });
  fireEvent.click(button);
  expect(screen.queryByRole('textbox', { name: 'Note 41' })).not.toBeInTheDocument();
  act(() => measure([{ contentRect: { width: 320 } }]));
  expect(screen.queryByRole('textbox', { name: 'Note 41' })).not.toBeInTheDocument();
  fireEvent.click(button);
  expect(screen.getByRole('textbox', { name: 'Note 41' })).toBeInTheDocument();
  expect(localStorage.getItem('table-preferences')).toBe(JSON.stringify({ headerPinned: false }));
});

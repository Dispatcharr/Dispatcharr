import { Box } from '@mantine/core';
import CustomTableHeader from './CustomTableHeader';
import { useEffect, useMemo, useRef, useState } from 'react';
import CustomTableBody from './CustomTableBody';

const CustomTable = ({ table }) => {
  const tableSize = table?.tableSize ?? 'default';
  const containerRef = useRef(null);
  const [narrow, setNarrow] = useState(false);
  const breakpoint = table.responsive?.breakpoint;
  useEffect(() => {
    if (
      !breakpoint ||
      !containerRef.current ||
      typeof ResizeObserver === 'undefined'
    )
      return;
    const observer = new ResizeObserver(([entry]) => {
      setNarrow(entry.contentRect.width < breakpoint);
    });
    observer.observe(containerRef.current);
    return () => observer.disconnect();
  }, [breakpoint]);

  // columnSizing is read here so the memo below re-runs when columns are resized.
  const columnSizing = table.getState().columnSizing;

  // Calculate minimum table width reactively based on column sizes.
  // Grow columns contribute only their minSize (not TanStack's default 150px)
  // so the wrapper doesn't force the table wider than its container.
  const minTableWidth = useMemo(() => {
    void columnSizing; // reactive trigger: recalculate when column sizes change
    const headerGroups = table.getHeaderGroups();
    if (!headerGroups || headerGroups.length === 0) return 0;

    return (
      headerGroups[0]?.headers.reduce((total, header) => {
        const colDef = header.column.columnDef;
        const size = colDef.grow
          ? (colDef.resizeMinSize ?? colDef.minSize ?? 0)
          : header.getSize();
        return total + size;
      }, 0) || 0
    );
  }, [table, columnSizing]);

  // CSS custom properties for each fixed-width column's current size and
  // flex-ratio columns' current allocation.
  // These are injected on the table wrapper and cascade to all descendant cells,
  // so body cells (which are memoized and don't re-render on resize) still pick
  // up the new width via CSS cascade without needing a React re-render.
  const columnSizeVars = useMemo(() => {
    void columnSizing;
    return table.getFlatHeaders().reduce((vars, header) => {
      if (!header.column.columnDef.grow || header.column.columnDef.flexRatio) {
        vars[`--header-${header.id}-size`] = `${header.getSize()}px`;
        if (header.column.columnDef.flexRatio) {
          vars[`--header-${header.id}-ratio`] = header.getSize();
        }
      }
      return vars;
    }, {});
  }, [table, columnSizing]);

  return (
    <Box
      ref={containerRef}
      role="table"
      aria-label={table.accessibleLabel ?? 'Data'}
      data-responsive={narrow || undefined}
      className={`divTable table-striped table-size-${tableSize} ${table.className ?? ''}`}
      data-table-id={table.tableId}
      style={{
        width: '100%',
        maxWidth: '100%',
        minWidth: table.responsive ? 0 : `${minTableWidth}px`,
        height: table.fillHeight ? '100%' : undefined,
        minHeight: 0,
        display: 'flex',
        flexDirection: 'column',
        overflowY: table.fillHeight ? 'auto' : undefined,
        ...columnSizeVars,
      }}
    >
      <CustomTableHeader
        filters={table.filters}
        getHeaderGroups={table.getHeaderGroups}
        allRowIds={table.allRowIds}
        headerCellRenderFns={table.headerCellRenderFns}
        onSelectAllChange={
          table.onSelectAllChange ? table.onSelectAllChange : null
        }
        selectedTableIds={table.selectedTableIds}
        headerPinned={table.headerPinned}
        enableDragDrop={table.enableDragDrop}
        onResetColumnSizing={table.onResetColumnSizing}
        onColumnResizePreview={table.onColumnResizePreview}
        onColumnResizeKey={table.onColumnResizeKey}
        minWidth={table.responsive ? minTableWidth : undefined}
      />
      <CustomTableBody
        getRowModel={table.getRowModel}
        bodyCellRenderFns={table.bodyCellRenderFns}
        expandedRowIds={table.expandedRowIds}
        expandedRowRenderer={table.expandedRowRenderer}
        renderBodyCell={table.renderBodyCell}
        getRowStyles={table.getRowStyles}
        tableCellProps={table.tableCellProps}
        enableDragDrop={table.enableDragDrop}
        selectedTableIdsSet={table.selectedTableIdsSet}
        handleRowClickRef={table.handleRowClickRef}
        tableSize={table.tableSize}
        responsive={table.responsive}
        narrow={narrow}
        activateRowOnClick={table.activateRowOnClick}
        rowStateKey={table.rowStateKey}
        rowReorderControls={table.rowReorderControls}
      />
    </Box>
  );
};

export default CustomTable;

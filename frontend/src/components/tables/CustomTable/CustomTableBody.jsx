import { Box, Flex } from '@mantine/core';
import React, {
  useRef,
  useState,
  useId,
  useLayoutEffect,
  useEffect,
} from 'react';
import { useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { GripVertical } from 'lucide-react';
import useChannelsTableStore from '../../../store/channelsTable';

const intrinsicRowHeights = {
  compact: '28px',
  default: '40px',
  large: '48px',
};

const MemoizedTableRow = React.memo(
  ({
    row,
    index,
    isExpanded,
    isSelected,
    renderBodyCellRef,
    expandedRowRendererRef,
    handleRowClickRef,
    getRowStylesRef,
    tableCellPropsRef,
    enableDragDrop,
    responsive,
    narrow,
    activateRowOnClick,
    rowReorderControlsRef,
  }) => {
    const [detailsOpen, setDetailsOpen] = useState(false);
    const rowDomId = useId();
    const rowRef = useRef(null);
    const gesture = useRef(null);
    const gestureCleanup = useRef(null);
    useEffect(() => () => gestureCleanup.current?.(), []);
    useLayoutEffect(() => {
      if (
        narrow &&
        rowRef.current?.contains(document.activeElement) &&
        document.activeElement.closest('[data-secondary]')
      ) {
        setDetailsOpen(true);
      }
    }, [narrow]);
    const secondaryCells = responsive
      ? row
          .getVisibleCells()
          .filter((cell) => !responsive.primaryColumns.includes(cell.column.id))
      : [];
    const renderBodyCell = renderBodyCellRef.current;
    const isUnlocked = useChannelsTableStore((s) => s.isUnlocked);
    const getRowStyles = getRowStylesRef.current;
    const tableCellProps = tableCellPropsRef.current;
    const customRowStyles = getRowStyles ? getRowStyles(row) : {};
    const customClassName = customRowStyles.className || '';
    delete customRowStyles.className;

    const content = (
      <>
        <Box
          key={`tr-${row.id}`}
          role="row"
          ref={rowRef}
          data-row-id={row.original.id}
          data-details-open={detailsOpen || undefined}
          tabIndex={activateRowOnClick ? 0 : undefined}
          aria-expanded={activateRowOnClick ? isExpanded : undefined}
          aria-controls={
            activateRowOnClick ? `${rowDomId}-expanded` : undefined
          }
          className={`tr ${index % 2 == 0 ? 'tr-even' : 'tr-odd'} ${customClassName}`}
          onMouseDown={(e) => {
            if (e.shiftKey) e.preventDefault();
          }}
          onPointerDown={(e) => {
            if (!activateRowOnClick) return;
            gestureCleanup.current?.();
            gesture.current = { x: e.clientX, y: e.clientY, canceled: false };
            const move = (event) => {
              const start = gesture.current;
              if (
                Math.hypot(event.clientX - start.x, event.clientY - start.y) > 8
              )
                start.canceled = true;
            };
            const cancel = () => {
              gesture.current.canceled = true;
              cleanup();
            };
            const cleanup = () => {
              window.removeEventListener('pointermove', move);
              window.removeEventListener('pointerup', cleanup);
              window.removeEventListener('pointercancel', cancel);
              gestureCleanup.current = null;
            };
            window.addEventListener('pointermove', move, { passive: true });
            window.addEventListener('pointerup', cleanup, { once: true });
            window.addEventListener('pointercancel', cancel, { once: true });
            gestureCleanup.current = cleanup;
          }}
          onClick={(e) => {
            if (activateRowOnClick && gesture.current?.canceled) return;
            handleRowClickRef?.current?.(row.original.id, e);
          }}
          onKeyDown={(e) => {
            if (
              !activateRowOnClick ||
              e.target !== e.currentTarget ||
              !['Enter', ' '].includes(e.key)
            )
              return;
            e.preventDefault();
            gesture.current = null;
            handleRowClickRef?.current?.(row.original.id, e);
          }}
          style={{
            display: 'flex',
            width: '100%',
            minWidth: '100%',
            ...(isSelected && {
              backgroundColor: '#163632',
            }),
            ...customRowStyles,
          }}
        >
          {row.getVisibleCells().map((cell) => {
            const secondary =
              responsive && !responsive.primaryColumns.includes(cell.column.id);
            const label =
              cell.column.columnDef.meta?.label ??
              (typeof cell.column.columnDef.header === 'string'
                ? cell.column.columnDef.header
                : cell.column.id);
            return (
              <Box
                className="td"
                role="cell"
                id={responsive ? `${rowDomId}-${cell.column.id}` : undefined}
                data-secondary={secondary || undefined}
                data-field-label={label}
                key={`td-${cell.id}`}
                data-column-id={cell.column.id}
                style={{
                  boxSizing: 'border-box',
                  ...(cell.column.columnDef.grow
                    ? {
                        flex: cell.column.columnDef.flexRatio
                          ? `var(--header-${cell.column.id}-ratio) 1 0%`
                          : `${cell.column.columnDef.grow === true ? 1 : cell.column.columnDef.grow} 1 0%`,
                        minWidth: 0,
                        ...(!cell.column.columnDef.flexRatio &&
                          cell.column.columnDef.maxSize && {
                            maxWidth: `${cell.column.columnDef.maxSize}px`,
                          }),
                      }
                    : {
                        flex: `0 0 var(--header-${cell.column.id}-size)`,
                        width: `var(--header-${cell.column.id}-size)`,
                        maxWidth: `var(--header-${cell.column.id}-size)`,
                      }),
                  ...(tableCellProps && tableCellProps({ cell })),
                }}
              >
                <Flex align="center" style={{ height: '100%' }}>
                  {responsive && (
                    <span className="responsive-field-label">{label}</span>
                  )}
                  {renderBodyCell({ row, cell })}
                </Flex>
              </Box>
            );
          })}
          {secondaryCells.length > 0 && (
            <Box role="cell" className="responsive-details-control">
              <button
                className="responsive-details-toggle"
                type="button"
                aria-expanded={detailsOpen}
                aria-controls={secondaryCells
                  .map((cell) => `${rowDomId}-${cell.column.id}`)
                  .join(' ')}
                aria-label={`${detailsOpen ? 'Hide' : 'Show'} details for ${responsive.rowLabel?.(row.original) ?? row.original.name ?? row.original.id}`}
                onClick={() => setDetailsOpen((open) => !open)}
              >
                {detailsOpen ? 'Hide details' : 'Show details'}
              </button>
            </Box>
          )}
        </Box>
        {isExpanded && (
          <Box id={`${rowDomId}-expanded`}>
            {expandedRowRendererRef.current({ row })}
          </Box>
        )}
      </>
    );

    if (!enableDragDrop) {
      return <Box>{content}</Box>;
    }

    return (
      <DraggableRowWrapper
        row={row}
        isUnlocked={isUnlocked}
        controls={isUnlocked ? rowReorderControlsRef?.current?.(row) : null}
        key={`row-${row.id}`}
      >
        {content}
      </DraggableRowWrapper>
    );
  },
  (prev, next) => {
    return (
      prev.row.original === next.row.original &&
      prev.index === next.index &&
      prev.isExpanded === next.isExpanded &&
      prev.isSelected === next.isSelected &&
      prev.enableDragDrop === next.enableDragDrop &&
      prev.activateRowOnClick === next.activateRowOnClick &&
      prev.responsive === next.responsive &&
      prev.narrow === next.narrow &&
      prev.tableSize === next.tableSize &&
      prev.visibleColumnIds === next.visibleColumnIds &&
      prev.rowStateKey === next.rowStateKey
    );
  }
);

const CustomTableBody = ({
  getRowModel,
  expandedRowIds,
  expandedRowRenderer,
  renderBodyCell,
  getRowStyles,
  tableCellProps,
  enableDragDrop = false,
  selectedTableIdsSet,
  handleRowClickRef,
  tableSize = 'default',
  responsive,
  narrow,
  activateRowOnClick,
  rowStateKey,
  rowReorderControls,
}) => {
  const renderBodyCellRef = useRef(renderBodyCell);
  renderBodyCellRef.current = renderBodyCell;
  const rowReorderControlsRef = useRef(rowReorderControls);
  rowReorderControlsRef.current = rowReorderControls;

  const expandedRowRendererRef = useRef(expandedRowRenderer);
  expandedRowRendererRef.current = expandedRowRenderer;

  const getRowStylesRef = useRef(getRowStyles);
  getRowStylesRef.current = getRowStyles;
  const tableCellPropsRef = useRef(tableCellProps);
  tableCellPropsRef.current = tableCellProps;

  const rows = getRowModel().rows;
  const intrinsicRowHeight =
    intrinsicRowHeights[tableSize] ?? intrinsicRowHeights.default;

  return (
    <Box
      role="rowgroup"
      className="tbody"
      style={{ flex: '0 0 auto', minHeight: 0 }}
    >
      {rows.map((row, index) => (
        <Box
          key={`row-${row.id}`}
          className="native-table-row"
          style={{
            contentVisibility: 'auto',
            containIntrinsicSize: `auto ${intrinsicRowHeight}`,
          }}
        >
          <MemoizedTableRow
            row={row}
            index={index}
            isExpanded={expandedRowIds.includes(row.original.id)}
            isSelected={
              selectedTableIdsSet
                ? selectedTableIdsSet.has(row.original.id)
                : false
            }
            renderBodyCellRef={renderBodyCellRef}
            expandedRowRendererRef={expandedRowRendererRef}
            handleRowClickRef={handleRowClickRef}
            getRowStylesRef={getRowStylesRef}
            tableCellPropsRef={tableCellPropsRef}
            enableDragDrop={enableDragDrop}
            responsive={responsive}
            narrow={narrow}
            activateRowOnClick={activateRowOnClick}
            rowStateKey={rowStateKey}
            rowReorderControlsRef={rowReorderControlsRef}
            tableSize={tableSize}
            visibleColumnIds={row
              .getVisibleCells()
              .map((cell) => cell.column.id)
              .join()}
          />
        </Box>
      ))}
    </Box>
  );
};

const DraggableRowWrapper = ({ row, isUnlocked, children, controls }) => {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({
    id: row.id,
    disabled: !isUnlocked || !!controls,
  });

  const dragStyle = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
    position: 'relative',
  };

  return (
    <Box ref={setNodeRef} style={dragStyle}>
      {isUnlocked && (
        <Box
          {...(!controls && attributes)}
          {...(!controls && listeners)}
          data-row-drag-handle={!controls || undefined}
          aria-label={
            controls
              ? undefined
              : `Reorder ${row.original.name ?? row.original.id}`
          }
          style={{
            position: 'absolute',
            left: 0,
            top: 0,
            bottom: 0,
            width: 24,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            cursor: controls ? undefined : isDragging ? 'grabbing' : 'grab',
            backgroundColor: 'rgba(255, 255, 255, 0.05)',
            borderRight: '1px solid rgba(255, 255, 255, 0.1)',
            borderBottom: '1px solid rgba(255, 255, 255, 0.05)',
            zIndex: 1,
            touchAction: controls ? undefined : 'none',
          }}
        >
          {controls || <GripVertical size={16} opacity={0.5} />}
        </Box>
      )}
      <div style={{ paddingLeft: isUnlocked ? 28 : 0, width: '100%' }}>
        {children}
      </div>
    </Box>
  );
};

export default CustomTableBody;

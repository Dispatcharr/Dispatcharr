import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import StreamForm from '../forms/Stream';
import CatchupIndicator from '../CatchupIndicator';
import usePlaylistsStore from '../../store/playlists';
import useChannelsStore from '../../store/channels';
import { copyToClipboard, useDebounce } from '../../utils';
import { buildLiveStreamUrl } from '../../utils/components/FloatingVideoUtils.js';
import {
  ArrowDownWideNarrow,
  ArrowUpDown,
  ArrowUpNarrowWide,
  Copy,
  EllipsisVertical,
  Eye,
  EyeOff,
  Filter,
  ListPlus,
  RotateCcw,
  Search,
  Square,
  SquareCheck,
  SquareMinus,
  SquarePlus,
} from 'lucide-react';
import {
  ActionIcon,
  Alert,
  Box,
  Button,
  Card,
  Center,
  Divider,
  Flex,
  Group,
  LoadingOverlay,
  Menu,
  MenuDivider,
  MenuDropdown,
  MenuItem,
  MenuLabel,
  MenuTarget,
  MultiSelect,
  NativeSelect,
  Pagination,
  Paper,
  Stack,
  Text,
  TextInput,
  Title,
  Tooltip,
  useMantineTheme,
} from '@mantine/core';
import { useNavigate } from 'react-router-dom';
import useSettingsStore from '../../store/settings';
import useVideoStore from '../../store/useVideoStore';
import useChannelsTableStore from '../../store/channelsTable';
import useWarningsStore from '../../store/warnings';
import { CustomTable } from './CustomTable';
import { useTable } from './CustomTable/useTable';
import useBrowserStorage from '../../hooks/useBrowserStorage';
import useContainerWidth from '../../hooks/useContainerWidth';
import { useMediaQuery } from '@mantine/hooks';
import ConfirmationDialog from '../ConfirmationDialog';
import CreateChannelModal from '../modals/CreateChannelModal';
import useStreamsTableStore from '../../store/streamsTable';
import { showNotification } from '../../utils/notificationUtils.js';
import { requeryChannels } from '../../utils/forms/ChannelUtils.js';
import API from '../../api.js';
import {
  linkSelectedStreams,
  appendFetchPageParams,
  createChannelFromStream,
  createChannelsFromStreamsAsync,
  deleteStream,
  deleteStreams,
  getAllStreamIds,
  getChannelNumberValue,
  getChannelProfileIds,
  getFilterParams,
  getStatsTooltip,
  getStreamFilterOptions,
  getStreams,
  queryStreamsTable,
  requeryStreams,
} from '../../utils/tables/StreamsTableUtils.js';

const streamResizableColumns = [
  { id: 'name', size: 240, minRatio: 0.12 },
  { id: 'group', size: 170, minRatio: 0.09 },
  { id: 'm3u', size: 170, minRatio: 0.09 },
  { id: 'tvg_id', size: 140, minRatio: 0.09 },
  { id: 'stats', size: 120, minRatio: 0.08 },
];

const defaultStreamColumnSizing = Object.fromEntries(
  streamResizableColumns.map(({ id, size }) => [id, size])
);

export const StreamRowActions = ({
  theme,
  row,
  editStream,
  handleDeleteStream,
  handleWatchStream,
  handleCreateChannelFromStream,
  narrow = false,
}) => {
  const [menuOpened, setMenuOpened] = useState(false);
  const [linking, setLinking] = useState(false);
  const targetChannelId = useChannelsTableStore(
    (state) =>
      state.expandedChannelId ||
      (state.selectedChannelIds.length === 1
        ? state.selectedChannelIds[0]
        : null)
  );
  const channelSelectionStreams = useChannelsTableStore(
    (state) =>
      state.channels.find((chan) => chan.id === targetChannelId)?.streams
  );

  const addStreamToChannel = async () => {
    if (linking) return;
    setLinking(true);
    try {
      await linkSelectedStreams(
        targetChannelId,
        [row.original.id],
        [row.original],
        channelSelectionStreams
      );
    } catch (error) {
      showNotification({
        title: 'Streams not linked',
        message: error.message,
        color: 'red',
      });
    } finally {
      setLinking(false);
    }
  };

  const onEdit = useCallback(() => {
    editStream(row.original);
  }, [row.original, editStream]);

  const onDelete = useCallback(() => {
    handleDeleteStream(row.original.id);
  }, [row.original.id, handleDeleteStream]);

  const onPreview = useCallback(() => {
    console.log(
      'Previewing stream:',
      row.original.name,
      'ID:',
      row.original.id,
      'Hash:',
      row.original.stream_hash
    );
    handleWatchStream(row.original.stream_hash, row.original.name);
  }, [row.original, handleWatchStream]); // Add proper dependencies to ensure correct stream

  const iconSize = 28;

  return (
    <>
      {!narrow && (
        <Tooltip label="Add to Channel" openDelay={500}>
          <span>
            <ActionIcon
              aria-label="Add to Channel"
              size={iconSize}
              color={theme.tailwind.blue[6]}
              variant="transparent"
              onClick={addStreamToChannel}
              style={{ background: 'none' }}
              disabled={
                linking ||
                !targetChannelId ||
                (channelSelectionStreams &&
                  channelSelectionStreams
                    .map((s) => s.id)
                    .includes(row.original.id))
              }
            >
              <ListPlus size={16} />
            </ActionIcon>
          </span>
        </Tooltip>
      )}

      {!narrow && (
        <Tooltip label="Create New Channel" openDelay={500}>
          <span>
            <ActionIcon
              aria-label="Create New Channel"
              size={iconSize}
              color={theme.tailwind.green[5]}
              variant="transparent"
              onClick={() => handleCreateChannelFromStream(row.original)}
            >
              <SquarePlus size={16} />
            </ActionIcon>
          </span>
        </Tooltip>
      )}

      {menuOpened ? (
        <Menu opened onChange={setMenuOpened}>
          <MenuTarget>
            <ActionIcon
              aria-label="More stream actions"
              variant="transparent"
              size={iconSize}
            >
              <EllipsisVertical size="18" />
            </ActionIcon>
          </MenuTarget>

          <MenuDropdown>
            {narrow && (
              <>
                <MenuItem
                  onClick={addStreamToChannel}
                  disabled={
                    linking ||
                    !targetChannelId ||
                    channelSelectionStreams?.some(
                      (stream) => stream.id === row.original.id
                    )
                  }
                >
                  Add to Channel
                </MenuItem>
                <MenuItem
                  onClick={() => handleCreateChannelFromStream(row.original)}
                >
                  Create New Channel
                </MenuItem>
              </>
            )}
            <MenuItem
              leftSection={<Copy size="14" />}
              onClick={() => copyToClipboard(row.original.url)}
            >
              <Text size="xs">Copy URL</Text>
            </MenuItem>
            <MenuItem onClick={onEdit} disabled={!row.original.is_custom}>
              <Text size="xs">Edit</Text>
            </MenuItem>
            <MenuItem onClick={onDelete} disabled={!row.original.is_custom}>
              <Text size="xs">Delete Stream</Text>
            </MenuItem>
            <MenuItem onClick={onPreview}>
              <Text size="xs">Preview Stream</Text>
            </MenuItem>
          </MenuDropdown>
        </Menu>
      ) : (
        <ActionIcon
          aria-label="More stream actions"
          variant="transparent"
          size={iconSize}
          onClick={() => setMenuOpened(true)}
        >
          <EllipsisVertical size="18" />
        </ActionIcon>
      )}
    </>
  );
};

const StreamsTable = ({ onReady }) => {
  const [paneRef, paneWidth] = useContainerWidth();
  const compactActions = paneWidth < 650;
  const mobileViewport = useMediaQuery('(max-width: 1050px)', undefined, {
    getInitialValueInEffect: false,
  });
  const mobileRows = mobileViewport && paneWidth < 600;
  const [headerPinned, setHeaderPinned] = useBrowserStorage(
    'channels-streams-header-pinned',
    true,
    { sync: true }
  );
  const theme = useMantineTheme();
  const hasSignaledReady = useRef(false);
  const hasFetchedOnce = useRef(false);
  const hasFetchedPlaylists = useRef(false);
  const hasFetchedChannelGroups = useRef(false);
  const tableScrollRef = useRef(null);

  /**
   * useState
   */
  const [stream, setStream] = useState(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [groupOptions, setGroupOptions] = useState([]);
  const [filtersOpened, setFiltersOpened] = useState(false);
  const [linking, setLinking] = useState(false);
  const [m3uOptions, setM3uOptions] = useState([]);
  const [hasStreams, setHasStreams] = useState(null);

  const [paginationString, setPaginationString] = useState('');
  const [isLoading, setIsLoading] = useState(true);
  const [queryError, setQueryError] = useState(false);
  const fetchVersionRef = useRef(0); // Track fetch version to prevent stale updates
  const lastFetchParamsRef = useRef(null); // Track last fetch params to prevent duplicate requests
  const fetchInProgressRef = useRef(false); // Track if a fetch is currently in progress
  const streamsExistRef = useRef(false);
  const existenceRequestRef = useRef(null);
  const lastIdsParamsRef = useRef(null); // De-dupe StrictMode double-fire of the IDs fetch
  const lastFilterOptionsParamsRef = useRef(null); // De-dupe StrictMode double-fire of the filter-options fetch

  // Channel creation modal state (bulk)
  const [channelNumberingModalOpen, setChannelNumberingModalOpen] =
    useState(false);
  const [numberingMode, setNumberingMode] = useState('provider'); // 'provider', 'auto', 'highest', or 'custom'
  const [customStartNumber, setCustomStartNumber] = useState(1);
  const [rememberChoice, setRememberChoice] = useState(false);
  const [bulkSelectedProfileIds, setBulkSelectedProfileIds] = useState([]);

  // Channel creation modal state (single)
  const [singleChannelModalOpen, setSingleChannelModalOpen] = useState(false);
  const [singleChannelMode, setSingleChannelMode] = useState('provider'); // 'provider', 'auto', 'highest', or 'specific'
  const [specificChannelNumber, setSpecificChannelNumber] = useState(1);
  const [rememberSingleChoice, setRememberSingleChoice] = useState(false);
  const [currentStreamForChannel, setCurrentStreamForChannel] = useState(null);
  const [singleSelectedProfileIds, setSingleSelectedProfileIds] = useState([]);

  // Confirmation dialog state
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [streamToDelete, setStreamToDelete] = useState(null);
  const [isBulkDelete, setIsBulkDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const DEFAULT_STREAMS_FILTERS = {
    name: '',
    channel_group: '',
    m3u_account: '',
    tvg_id: '',
    unassigned: false,
    hide_stale: false,
    is_catchup: false,
  };
  const [filters, setFilters] = useBrowserStorage(
    'streams-table-filters',
    DEFAULT_STREAMS_FILTERS,
    { storage: 'session' }
  );
  const [columnSizing, setColumnSizing] = useBrowserStorage(
    'streams-table-column-sizing',
    defaultStreamColumnSizing
  );

  useEffect(() => {
    const scrollContainer = tableScrollRef.current;
    if (!scrollContainer) return;

    const updateOverflow = () => {
      const overflow =
        scrollContainer.scrollWidth - scrollContainer.clientWidth;
      scrollContainer.style.overflowX = overflow > 1 ? 'auto' : 'hidden';
    };

    const observer =
      typeof ResizeObserver === 'undefined'
        ? null
        : new ResizeObserver(updateOverflow);
    observer?.observe(scrollContainer);
    if (scrollContainer.firstElementChild) {
      observer?.observe(scrollContainer.firstElementChild);
    }
    updateOverflow();

    return () => {
      observer?.disconnect();
      scrollContainer.style.removeProperty('overflow-x');
    };
    // Re-bind when the scroll container mounts with table content. The observer
    // itself handles size changes during column resize.
  }, [hasStreams]);

  // Column visibility - persisted to localStorage
  // Default visible: name, group, m3u
  // Default hidden: tvg_id, stats
  const DEFAULT_COLUMN_VISIBILITY = {
    actions: true,
    select: true,
    name: true,
    group: true,
    m3u: true,
    tvg_id: false,
    stats: false,
  };

  const [storedColumnVisibility, setStoredColumnVisibility] = useBrowserStorage(
    'streams-table-column-visibility',
    null // Use null as default to detect fresh install
  );

  // Merge defaults with stored values, ensuring all columns have values
  // - Fresh install (null): use defaults
  // - Existing users: merge settings with defaults for any new columns
  const columnVisibility = useMemo(() => {
    if (!storedColumnVisibility || typeof storedColumnVisibility !== 'object') {
      return DEFAULT_COLUMN_VISIBILITY;
    }
    // Merge: start with defaults, overlay stored values only for keys that exist in defaults
    const merged = { ...DEFAULT_COLUMN_VISIBILITY };
    for (const key of Object.keys(DEFAULT_COLUMN_VISIBILITY)) {
      if (
        key in storedColumnVisibility &&
        typeof storedColumnVisibility[key] === 'boolean'
      ) {
        merged[key] = storedColumnVisibility[key];
      }
    }
    return merged;
  }, [storedColumnVisibility]);

  const pairedColumnSizing = useMemo(
    () =>
      streamResizableColumns.filter(({ id }) => columnVisibility[id] !== false),
    [columnVisibility]
  );
  const lastResizableColumnId =
    pairedColumnSizing[pairedColumnSizing.length - 1]?.id;

  const setColumnVisibility = (newValue) => {
    if (typeof newValue === 'function') {
      setStoredColumnVisibility((prev) => {
        const prevMerged =
          prev && typeof prev === 'object'
            ? { ...DEFAULT_COLUMN_VISIBILITY, ...prev }
            : DEFAULT_COLUMN_VISIBILITY;
        return newValue(prevMerged);
      });
    } else {
      setStoredColumnVisibility(newValue);
    }
  };

  const toggleColumnVisibility = (columnId) => {
    setColumnVisibility((prev) => ({
      ...prev,
      [columnId]: !prev[columnId],
    }));
  };

  const resetColumnVisibility = () => {
    setStoredColumnVisibility(DEFAULT_COLUMN_VISIBILITY);
  };

  const debouncedFilters = useDebounce(filters, 500, () => {
    // Reset to first page whenever filters change to avoid "Invalid page" errors
    setPagination({
      ...pagination,
      pageIndex: 0,
    });
  });

  const navigate = useNavigate();

  /**
   * Stores
   */
  const playlists = usePlaylistsStore((s) => s.playlists);
  const fetchPlaylists = usePlaylistsStore((s) => s.fetchPlaylists);
  const playlistsLoading = usePlaylistsStore((s) => s.isLoading);

  // Get direct access to channel groups without depending on other data
  const fetchChannelGroups = useChannelsStore((s) => s.fetchChannelGroups);
  const channelGroups = useChannelsStore((s) => s.channelGroups);

  const targetChannelId = useChannelsTableStore(
    (state) =>
      state.expandedChannelId ||
      (state.selectedChannelIds.length === 1
        ? state.selectedChannelIds[0]
        : null)
  );
  const channelSelectionStreams = useChannelsTableStore(
    (state) =>
      state.channels.find((chan) => chan.id === targetChannelId)?.streams
  );
  const channelProfiles = useChannelsStore((s) => s.profiles);
  const targetChannelName = useChannelsTableStore((state) => {
    const target = state.channels.find(
      (channel) => channel.id === targetChannelId
    );
    return target?.effective_name ?? target?.name;
  });
  const selectedProfileId = useChannelsStore((s) => s.selectedProfileId);
  const env_mode = useSettingsStore((s) => s.environment.env_mode);
  const showVideo = useVideoStore((s) => s.showVideo);
  const videoIsVisible = useVideoStore((s) => s.isVisible);

  const data = useStreamsTableStore((s) => s.streams);
  const pageCount = useStreamsTableStore((s) => s.pageCount);
  const totalCount = useStreamsTableStore((s) => s.totalCount);
  const previousTotalCount = useRef(totalCount);
  const rowPresentationKey = useMemo(
    () => ({}),
    [
      targetChannelId,
      channelSelectionStreams,
      compactActions,
      channelGroups,
      playlists,
    ]
  );
  const allRowIds = useStreamsTableStore((s) => s.allQueryIds);
  const setAllRowIds = useStreamsTableStore((s) => s.setAllQueryIds);
  const pagination = useStreamsTableStore((s) => s.pagination);
  const setPagination = useStreamsTableStore((s) => s.setPagination);
  const sorting = useStreamsTableStore((s) => s.sorting);
  const setSorting = useStreamsTableStore((s) => s.setSorting);
  const resetColumnSizing = useCallback(() => {
    setColumnSizing({ ...defaultStreamColumnSizing });
    setSorting([{ id: 'name', desc: false }]);
  }, [setColumnSizing, setSorting]);
  const selectedStreamIds = useStreamsTableStore((s) => s.selectedStreamIds);
  const setSelectedStreamIds = useStreamsTableStore(
    (s) => s.setSelectedStreamIds
  );

  // Warnings store for "remember choice" functionality
  const suppressWarning = useWarningsStore((s) => s.suppressWarning);
  const isWarningSuppressed = useWarningsStore((s) => s.isWarningSuppressed);

  const handleSelectClick = (e) => {
    e.stopPropagation();
    e.preventDefault();
  };

  /**
   * useMemo
   */
  const columns = useMemo(
    () => [
      {
        id: 'actions',
        size: compactActions ? 32 : 84,
        minSize: 0,
        enableResizing: false,
      },
      {
        id: 'select',
        size: columnSizing.select || 30,
        minSize: 30,
        enableResizing: false,
      },
      {
        header: 'Name',
        accessorKey: 'name',
        grow: true,
        flexRatio: true,
        size: columnSizing.name || 240,
        minSize: 0,
        enableResizing: lastResizableColumnId !== 'name',
        cell: ({ getValue, row }) => (
          <Flex align="center" gap={6} style={{ minWidth: 0 }}>
            <Tooltip label={getValue()} openDelay={500}>
              <Box
                style={{
                  whiteSpace: 'pre',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  minWidth: 0,
                  flex: 1,
                }}
              >
                {getValue()}
              </Box>
            </Tooltip>
            <CatchupIndicator
              isCatchup={row.original.is_catchup}
              catchupDays={row.original.catchup_days}
            />
          </Flex>
        ),
      },
      {
        header: 'Group',
        id: 'group',
        accessorFn: (row) =>
          channelGroups[row.channel_group]
            ? channelGroups[row.channel_group].name
            : '',
        size: columnSizing.group || 170,
        minSize: 0,
        grow: true,
        flexRatio: true,
        enableResizing: lastResizableColumnId !== 'group',
        cell: ({ getValue }) => (
          <Tooltip label={getValue()} openDelay={500}>
            <Box
              style={{
                whiteSpace: 'pre',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
              }}
            >
              {getValue()}
            </Box>
          </Tooltip>
        ),
      },
      {
        header: 'M3U',
        id: 'm3u',
        size: columnSizing.m3u || 170,
        minSize: 0,
        grow: true,
        flexRatio: true,
        enableResizing: lastResizableColumnId !== 'm3u',
        accessorFn: (row) =>
          playlists.find((playlist) => playlist.id === row.m3u_account)?.name,
        cell: ({ getValue }) => (
          <Tooltip label={getValue()} openDelay={500}>
            <Box
              style={{
                whiteSpace: 'nowrap',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
              }}
            >
              {getValue()}
            </Box>
          </Tooltip>
        ),
      },
      {
        header: 'TVG-ID',
        id: 'tvg_id',
        accessorKey: 'tvg_id',
        size: columnSizing.tvg_id || 140,
        minSize: 0,
        grow: true,
        flexRatio: true,
        enableResizing: lastResizableColumnId !== 'tvg_id',
        cell: ({ getValue }) => (
          <Tooltip label={getValue()} openDelay={500}>
            <Box
              style={{
                whiteSpace: 'nowrap',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
              }}
            >
              {getValue()}
            </Box>
          </Tooltip>
        ),
      },
      {
        header: 'Stats',
        id: 'stats',
        accessorKey: 'stream_stats',
        size: columnSizing.stats || 120,
        minSize: 0,
        grow: true,
        flexRatio: true,
        enableResizing: lastResizableColumnId !== 'stats',
        cell: ({ getValue }) => {
          const stats = getValue();
          if (!stats)
            return (
              <Text size="xs" c="dimmed">
                -
              </Text>
            );

          const { compactDisplay, tooltipContent } = getStatsTooltip(stats);

          return (
            <Tooltip
              label={
                <Text size="xs" style={{ whiteSpace: 'pre-line' }}>
                  {tooltipContent}
                </Text>
              }
              openDelay={500}
              multiline
              w={220}
            >
              <Box
                style={{
                  whiteSpace: 'nowrap',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                }}
              >
                <Text size="xs">{compactDisplay}</Text>
              </Box>
            </Tooltip>
          );
        },
      },
      {
        // Reserve space for the header reset action after the final data column.
        id: 'spacer',
        size: 28,
        minSize: 28,
        enableResizing: false,
        enableHiding: false,
        header: '',
        cell: () => null,
      },
    ],
    // Column sizing is managed by TanStack after initialization.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [channelGroups, playlists, lastResizableColumnId, compactActions]
  );

  /**
   * Functions
   */
  const handleFilterChange = (e) => {
    const { name, value } = e.target;
    setFilters((prev) => ({
      ...prev,
      [name]: value,
    }));
  };

  const handleGroupChange = (value) => {
    setFilters((prev) => ({
      ...prev,
      channel_group: value && value.length > 0 ? value.join(',') : '',
    }));
  };

  const handleM3UChange = (value) => {
    setFilters((prev) => ({
      ...prev,
      m3u_account: value && value.length > 0 ? value.join(',') : '',
    }));
  };

  const toggleUnassignedOnly = () => {
    setFilters((prev) => ({
      ...prev,
      unassigned: !prev.unassigned,
    }));
  };

  const toggleHideStale = () => {
    setFilters((prev) => ({
      ...prev,
      hide_stale: !prev.hide_stale,
    }));
  };

  const toggleCatchupOnly = () => {
    setFilters((prev) => ({
      ...prev,
      is_catchup: !prev.is_catchup,
    }));
  };

  // Build a URLSearchParams object containing only the filter portion of the
  // query. Page-rows fetches add page/page_size/ordering on top of this.
  const buildFilterParams = useCallback(() => {
    return getFilterParams(debouncedFilters);
  }, [debouncedFilters]);

  // Fetch the visible page of stream rows. Depends on pagination, sorting,
  // and filters.
  const fetchPageData = useCallback(
    async ({ showLoader = true } = {}) => {
      const params = buildFilterParams();
      appendFetchPageParams(params, pagination, sorting);

      const paramsString = params.toString();

      // Skip if same fetch is already in progress (prevents StrictMode double-fetch)
      if (
        fetchInProgressRef.current &&
        lastFetchParamsRef.current === paramsString
      ) {
        return;
      }

      const currentFetchVersion = ++fetchVersionRef.current;
      lastFetchParamsRef.current = paramsString;
      fetchInProgressRef.current = true;

      if (showLoader) {
        setIsLoading(true);
      }
      setQueryError(false);

      try {
        const result = await queryStreamsTable(params);

        fetchInProgressRef.current = false;

        if (currentFetchVersion !== fetchVersionRef.current) {
          return;
        }
        if (!Array.isArray(result?.results)) setQueryError(true);

        if (result?.count > 0) {
          streamsExistRef.current = true;
          setHasStreams(true);
        }

        if (!hasSignaledReady.current && onReady) {
          hasSignaledReady.current = true;
          onReady();
        }
      } catch (error) {
        fetchInProgressRef.current = false;

        if (currentFetchVersion !== fetchVersionRef.current) {
          return;
        }
        console.error('Error fetching data:', error);
        setQueryError(true);
      }

      if (currentFetchVersion !== fetchVersionRef.current) {
        return;
      }

      hasFetchedOnce.current = true;
      if (showLoader) {
        setIsLoading(false);
      }
    },
    [pagination, sorting, buildFilterParams, onReady]
  );

  // Bulk creation: create channels from selected streams asynchronously
  const createChannelsFromStreams = async () => {
    if (selectedStreamIds.length === 0) return;

    // Set default profile selection based on current profile filter
    const defaultProfileIds =
      selectedProfileId === '0' ? ['all'] : [selectedProfileId];
    setBulkSelectedProfileIds(defaultProfileIds);

    // Check if user has suppressed the channel numbering dialog
    const actionKey = 'channel-numbering-choice';
    if (isWarningSuppressed(actionKey)) {
      // Use the remembered settings or default to 'provider' mode
      const savedMode =
        localStorage.getItem('channel-numbering-mode') || 'provider';
      const savedStartNumber =
        localStorage.getItem('channel-numbering-start') || '1';

      const startingChannelNumberValue = getChannelNumberValue(
        savedMode,
        savedStartNumber
      );

      await executeChannelCreation(
        startingChannelNumberValue,
        defaultProfileIds
      );
    } else {
      setChannelNumberingModalOpen(true);
    }
  };

  const resolveSelectedStream = async (streamId) => {
    const streamFromCurrentPage = data.find(
      (candidate) => Number(candidate.id) === Number(streamId)
    );
    if (streamFromCurrentPage) {
      return streamFromCurrentPage;
    }

    const response = await getStreams([streamId]);
    return (
      response?.find(
        (candidate) => Number(candidate.id) === Number(streamId)
      ) ?? null
    );
  };

  const createChannelsFromSelection = async () => {
    if (selectedStreamIds.length === 1) {
      const selectedStream = await resolveSelectedStream(selectedStreamIds[0]);
      if (selectedStream) {
        await handleCreateChannelFromStream(selectedStream);
      } else {
        showNotification({
          color: 'red',
          title: 'Stream not found',
          message:
            'The selected stream could not be resolved. Please refresh and try again.',
        });
      }
      return;
    }

    await createChannelsFromStreams();
  };

  // Separate function to actually execute the channel creation
  const executeChannelCreation = async (
    startingChannelNumberValue,
    profileIds = null
  ) => {
    try {
      const channelProfileIds = getChannelProfileIds(
        profileIds,
        selectedProfileId
      );

      // Use the async API for all bulk operations
      const response = await createChannelsFromStreamsAsync(
        selectedStreamIds,
        channelProfileIds,
        startingChannelNumberValue
      );

      console.log(
        `Bulk creation task started: ${response.task_id} for ${response.stream_count} streams`
      );

      // Clear selection since the task has started
      setSelectedStreamIds([]);
      table.setSelectedTableIds([]);

      // Note: This is a background task, so the update happens on WebSocket completion
    } catch (error) {
      console.error('Error starting bulk channel creation:', error);
      // Error notifications will be handled by WebSocket
    }
  };

  // Handle confirming the channel numbering modal
  const handleChannelNumberingConfirm = async () => {
    // Save the choice if user wants to remember it
    if (rememberChoice) {
      suppressWarning('channel-numbering-choice');
      localStorage.setItem('channel-numbering-mode', numberingMode);
      if (numberingMode === 'custom') {
        localStorage.setItem(
          'channel-numbering-start',
          customStartNumber.toString()
        );
      }
    }

    // Convert mode to API value
    const startingChannelNumberValue = getChannelNumberValue(
      numberingMode,
      customStartNumber
    );

    setChannelNumberingModalOpen(false);
    await executeChannelCreation(
      startingChannelNumberValue,
      bulkSelectedProfileIds
    );
  };

  const handleBulkNumberingModeChange = (nextMode) => {
    setNumberingMode(nextMode);
  };

  const editStream = async (stream = null) => {
    setStream(stream);
    setModalOpen(true);
  };

  const handleDeleteStream = async (id) => {
    // Get stream details for the confirmation dialog
    const streamObj = data.find((s) => s.id === id);
    setStreamToDelete(streamObj);
    setDeleteTarget(id);
    setIsBulkDelete(false);

    // Skip warning if it's been suppressed
    if (isWarningSuppressed('delete-stream')) {
      return executeDeleteStream(id);
    }

    setConfirmDeleteOpen(true);
  };

  const executeDeleteStream = async (id) => {
    setDeleting(true);
    setIsLoading(true);
    try {
      await deleteStream(id);
      // Clear the selection for the deleted stream
      setSelectedStreamIds([]);
      table.setSelectedTableIds([]);
    } finally {
      setDeleting(false);
      setIsLoading(false);
      setConfirmDeleteOpen(false);
    }
  };

  const handleDeleteStreams = async () => {
    setIsBulkDelete(true);
    setStreamToDelete(null);

    // Skip warning if it's been suppressed
    if (isWarningSuppressed('delete-streams')) {
      return executeDeleteStreams();
    }

    setConfirmDeleteOpen(true);
  };

  const executeDeleteStreams = async () => {
    setDeleting(true);
    setIsLoading(true);
    try {
      await deleteStreams(selectedStreamIds);
      setSelectedStreamIds([]);
      table.setSelectedTableIds([]);
    } finally {
      setDeleting(false);
      setIsLoading(false);
      setConfirmDeleteOpen(false);
    }
  };

  const closeStreamForm = async () => {
    setStream(null);
    setModalOpen(false);
    setIsLoading(true);
    try {
      await requeryStreams();
    } finally {
      setIsLoading(false);
    }
  };

  // Single channel creation functions
  const handleCreateChannelFromStream = async (stream) => {
    // Set default profile selection based on current profile filter
    const defaultProfileIds =
      selectedProfileId === '0' ? ['all'] : [selectedProfileId];
    setSingleSelectedProfileIds(defaultProfileIds);

    // Check if user has suppressed the single channel numbering dialog
    const actionKey = 'single-channel-numbering-choice';
    if (isWarningSuppressed(actionKey)) {
      // Use the remembered settings or default to 'provider' mode
      const savedMode =
        localStorage.getItem('single-channel-numbering-mode') || 'provider';
      const savedChannelNumber =
        localStorage.getItem('single-channel-numbering-specific') || '1';

      const channelNumberValue = getChannelNumberValue(
        savedMode,
        savedChannelNumber
      );

      await executeSingleChannelCreation(
        stream,
        channelNumberValue,
        defaultProfileIds
      );
    } else {
      // Show the modal to let user choose
      setCurrentStreamForChannel(stream);
      setSingleChannelModalOpen(true);
    }
  };

  // Separate function to actually execute single channel creation
  const executeSingleChannelCreation = async (
    stream,
    channelNumber = null,
    profileIds = null
  ) => {
    const channelProfileIds = getChannelProfileIds(
      profileIds,
      selectedProfileId
    );
    await createChannelFromStream({
      name: stream.name,
      channel_number: channelNumber,
      stream_id: stream.id,
      channel_profile_ids: channelProfileIds,
    });
    await requeryChannels();
  };

  // Handle confirming the single channel numbering modal
  const handleSingleChannelNumberingConfirm = async () => {
    // Save the choice if user wants to remember it
    if (rememberSingleChoice) {
      suppressWarning('single-channel-numbering-choice');
      localStorage.setItem('single-channel-numbering-mode', singleChannelMode);
      if (singleChannelMode === 'specific') {
        localStorage.setItem(
          'single-channel-numbering-specific',
          specificChannelNumber.toString()
        );
      }
    }

    // Convert mode to API value
    const channelNumberValue = getChannelNumberValue(
      singleChannelMode,
      specificChannelNumber
    );

    setSingleChannelModalOpen(false);
    await executeSingleChannelCreation(
      currentStreamForChannel,
      channelNumberValue,
      singleSelectedProfileIds
    );
  };

  const handleSingleNumberingModeChange = (nextMode) => {
    setSingleChannelMode(nextMode);
  };

  const handleAddStreamsToChannel = async () => {
    if (linking) return;
    setLinking(true);
    try {
      await linkSelectedStreams(
        targetChannelId,
        selectedStreamIds,
        data,
        channelSelectionStreams
      );
    } catch (error) {
      showNotification({
        title: 'Streams not linked',
        message: error.message,
        color: 'red',
      });
    } finally {
      setLinking(false);
    }
  };

  const onRowSelectionChange = (updatedIds) => {
    setSelectedStreamIds(updatedIds);
  };

  const onPageSizeChange = (e) => {
    const newPageSize = parseInt(e.target.value);
    setPagination({
      ...pagination,
      pageIndex: 0,
      pageSize: newPageSize,
    });
  };

  const onPageIndexChange = (pageIndex) => {
    if (!pageIndex || pageIndex > pageCount) {
      return;
    }

    setPagination({
      ...pagination,
      pageIndex: pageIndex - 1,
    });
  };

  function handleWatchStream(streamHash, streamName) {
    let vidUrl = buildLiveStreamUrl(`/proxy/ts/stream/${streamHash}`);
    if (env_mode == 'dev') {
      vidUrl = `${window.location.protocol}//${window.location.hostname}:5656${vidUrl}`;
    }
    showVideo(vidUrl, 'live', streamName ? { name: streamName } : null);
  }

  const onSortingChange = (column) => {
    const sortField = sorting[0]?.id;
    const sortDirection = sorting[0]?.desc;

    if (sortField === column) {
      if (sortDirection === false) {
        setSorting([
          {
            id: column,
            desc: true,
          },
        ]);
      } else {
        // Reset to default sort (name ascending) instead of clearing
        setSorting([{ id: 'name', desc: false }]);
      }
    } else {
      setSorting([
        {
          id: column,
          desc: false,
        },
      ]);
    }
  };

  const renderHeaderCell = (header) => {
    let sortingIcon = ArrowUpDown;
    if (sorting[0]?.id == header.id) {
      if (sorting[0].desc === false) {
        sortingIcon = ArrowUpNarrowWide;
      } else {
        sortingIcon = ArrowDownWideNarrow;
      }
    }

    switch (header.id) {
      case 'name':
        return (
          <Flex align="center" style={{ width: '100%', flex: 1 }}>
            <TextInput
              name="name"
              placeholder="Name"
              value={filters.name || ''}
              onClick={(e) => e.stopPropagation()}
              onChange={handleFilterChange}
              size="xs"
              variant="unstyled"
              className="table-input-header"
              leftSection={<Search size={14} opacity={0.5} />}
              style={{ flex: 1, minWidth: 0 }}
              rightSectionPointerEvents="auto"
              rightSectionWidth={32}
              rightSection={
                <ActionIcon
                  className="workspace-sort-control"
                  variant="transparent"
                  size={28}
                  aria-label="Sort streams by name"
                  onClick={(e) => {
                    e.stopPropagation();
                    onSortingChange('name');
                  }}
                >
                  {React.createElement(sortingIcon, { size: 14 })}
                </ActionIcon>
              }
            />
          </Flex>
        );

      case 'group': {
        const selectedGroups = filters.channel_group
          ? filters.channel_group.split(',').filter(Boolean)
          : [];
        return (
          <MultiSelect
            placeholder="Group"
            comboboxProps={{ withinPortal: !header.inPopover }}
            searchable
            size="xs"
            nothingFoundMessage="No options"
            onClick={handleSelectClick}
            onChange={handleGroupChange}
            value={selectedGroups}
            data={[...new Set([...groupOptions, ...selectedGroups])]}
            variant="unstyled"
            className="table-input-header custom-multiselect"
            clearable
            style={{ width: '100%' }}
            rightSectionPointerEvents="auto"
            rightSection={React.createElement(sortingIcon, {
              onClick: (e) => {
                e.stopPropagation();
                onSortingChange('group');
              },
              size: 14,
              style: { cursor: 'pointer' },
            })}
          />
        );
      }

      case 'm3u': {
        const selectedM3Us = filters.m3u_account
          ? filters.m3u_account.split(',').filter(Boolean)
          : [];
        return (
          <Flex align="center" style={{ width: '100%', flex: 1 }}>
            <MultiSelect
              placeholder="M3U"
              comboboxProps={{ withinPortal: !header.inPopover }}
              searchable
              clearable
              size="xs"
              nothingFoundMessage="No options"
              onClick={handleSelectClick}
              onChange={handleM3UChange}
              value={selectedM3Us}
              data={[
                ...m3uOptions,
                ...selectedM3Us
                  .filter(
                    (id) => !m3uOptions.some((option) => option.value === id)
                  )
                  .map((value) => ({
                    value,
                    label:
                      playlists.find(
                        (playlist) => String(playlist.id) === value
                      )?.name ?? `Provider ${value}`,
                  })),
              ]}
              variant="unstyled"
              className="table-input-header custom-multiselect"
              style={{ flex: 1, minWidth: 0 }}
              rightSectionPointerEvents="auto"
              rightSection={React.createElement(sortingIcon, {
                onClick: (e) => {
                  e.stopPropagation();
                  onSortingChange('m3u');
                },
                size: 14,
                style: { cursor: 'pointer' },
              })}
            />
          </Flex>
        );
      }

      case 'tvg_id':
        return (
          <Flex align="center" style={{ width: '100%', flex: 1 }}>
            <TextInput
              name="tvg_id"
              placeholder="TVG-ID"
              value={filters.tvg_id || ''}
              onClick={(e) => e.stopPropagation()}
              onChange={handleFilterChange}
              size="xs"
              variant="unstyled"
              className="table-input-header"
              leftSection={<Search size={14} opacity={0.5} />}
              style={{ flex: 1, minWidth: 0 }}
              rightSectionPointerEvents="auto"
              rightSection={React.createElement(sortingIcon, {
                onClick: (e) => {
                  e.stopPropagation();
                  onSortingChange('tvg_id');
                },
                size: 14,
                style: { cursor: 'pointer' },
              })}
            />
          </Flex>
        );

      case 'stats':
        return (
          <Flex align="center" style={{ width: '100%', flex: 1 }}>
            <div
              className="table-input-header"
              style={{
                flex: 1,
                minWidth: 75,
                display: 'flex',
                alignItems: 'center',
                pointerEvents: 'none',
                userSelect: 'none',
                cursor: 'default',
                color: '#cfcfcf',
                fontWeight: 400,
                fontSize: 14,
                lineHeight: '1',
              }}
            >
              <span style={{ width: '100%' }}>Stats</span>
            </div>
          </Flex>
        );
    }
  };

  const renderBodyCell = ({ cell, row }) => {
    switch (cell.column.id) {
      case 'actions':
        return (
          <StreamRowActions
            key={row.original.id}
            theme={theme}
            row={row}
            editStream={editStream}
            handleDeleteStream={handleDeleteStream}
            handleWatchStream={handleWatchStream}
            handleCreateChannelFromStream={handleCreateChannelFromStream}
            narrow={compactActions}
          />
        );
    }
  };

  const table = useTable({
    headerPinned,
    setHeaderPinned,
    columns,
    data,
    allRowIds,
    filters,
    pagination,
    sorting,
    columnSizing,
    setColumnSizing,
    pairedColumnSizing,
    tableId: 'streams-table',
    className: `workspace-table ${mobileRows ? 'workspace-mobile-table' : ''}`,
    accessibleLabel: 'Streams',
    activateRowOnClick: true,
    expandedRowRenderer: ({ row }) => (
      <Box p="sm" className="workspace-stream-details">
        <Text size="sm" style={{ overflowWrap: 'anywhere' }}>
          {row.original.name}
        </Text>
        <Text size="xs" style={{ overflowWrap: 'anywhere' }}>
          URL: {row.original.url}
        </Text>
        <Text size="xs">TVG-ID: {row.original.tvg_id || 'None'}</Text>
        <Text size="xs">
          Group: {channelGroups[row.original.channel_group]?.name || 'None'}
        </Text>
        <Text size="xs">
          M3U:{' '}
          {playlists.find(
            (playlist) => playlist.id === row.original.m3u_account
          )?.name || 'None'}
        </Text>
        <Text size="xs" style={{ whiteSpace: 'pre-wrap' }}>
          {row.original.stream_stats
            ? getStatsTooltip(row.original.stream_stats).tooltipContent
            : 'No stream statistics available'}
        </Text>
      </Box>
    ),
    rowStateKey: rowPresentationKey,
    isRowUnavailable: (stream) =>
      channelSelectionStreams?.some((linked) => linked.id === stream.id),
    onResetColumnSizing: resetColumnSizing,
    fillHeight: true,
    onColumnVisibilityChange: setColumnVisibility,
    onRowSelectionChange: onRowSelectionChange,
    manualPagination: true,
    manualSorting: true,
    manualFiltering: true,
    enableRowSelection: true,
    state: {
      pagination,
      sorting,
      columnVisibility: mobileRows
        ? { ...columnVisibility, name: true, group: true, m3u: true }
        : columnVisibility,
    },
    headerCellRenderFns: {
      name: renderHeaderCell,
      group: renderHeaderCell,
      m3u: renderHeaderCell,
      tvg_id: renderHeaderCell,
      stats: renderHeaderCell,
    },
    bodyCellRenderFns: {
      actions: renderBodyCell,
    },
    getRowStyles: (row) => {
      if (row.original.is_stale) {
        return {
          className: 'stale-stream-row',
        };
      }
      return {};
    },
  });

  /**
   * useEffects
   */
  useEffect(() => {
    let cancelled = false;
    if (!existenceRequestRef.current) {
      existenceRequestRef.current = API.queryStreams(
        new URLSearchParams({ page: '1', page_size: '1' })
      );
    }
    existenceRequestRef.current
      .then((result) => {
        if (!cancelled && typeof result?.count === 'number') {
          setHasStreams(streamsExistRef.current || result.count > 0);
        }
      })
      .catch((error) => {
        console.error('Error checking for streams:', error);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Mutation-triggered requeries update the table store directly.
  useEffect(() => {
    if (totalCount !== previousTotalCount.current && totalCount > 0) {
      streamsExistRef.current = true;
      setHasStreams(true);
    }
    previousTotalCount.current = totalCount;
  }, [totalCount]);

  useEffect(() => {
    // Load page rows independently, don't wait for logos or other data
    fetchPageData();
  }, [fetchPageData]);

  // The full ID list and filter options only depend on filters, not pagination
  // or sort order, so they get their own effects to avoid refetching on every
  // page change or sort toggle.
  useEffect(() => {
    const params = buildFilterParams();
    const paramsString = params.toString();
    if (lastIdsParamsRef.current === paramsString) {
      return;
    }
    lastIdsParamsRef.current = paramsString;
    let cancelled = false;
    (async () => {
      const ids = await getAllStreamIds(params);
      if (!cancelled && ids) {
        setAllRowIds(ids);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [buildFilterParams, setAllRowIds]);

  useEffect(() => {
    const params = buildFilterParams();
    const paramsString = params.toString();
    if (lastFilterOptionsParamsRef.current === paramsString) {
      return;
    }
    lastFilterOptionsParamsRef.current = paramsString;
    let cancelled = false;
    (async () => {
      const filterOptions = await getStreamFilterOptions(params);
      if (cancelled || !filterOptions || typeof filterOptions !== 'object') {
        return;
      }
      setGroupOptions(
        (filterOptions.groups || [])
          .filter((group) => group != null && group !== '')
          .map((group) => String(group))
      );
      setM3uOptions(
        (filterOptions.m3u_accounts || [])
          .filter((m3u) => m3u && m3u.id != null && m3u.name)
          .map((m3u) => ({
            label: String(m3u.name),
            value: String(m3u.id),
          }))
      );
    })();
    return () => {
      cancelled = true;
      lastFilterOptionsParamsRef.current = null;
    };
  }, [buildFilterParams]);

  // Refetch page rows when video player closes to update stream stats
  const prevVideoVisible = useRef(false);
  useEffect(() => {
    if (prevVideoVisible.current && !videoIsVisible) {
      // Video was closed, refetch to get updated stream stats
      fetchPageData({ showLoader: false });
    }
    prevVideoVisible.current = videoIsVisible;
  }, [videoIsVisible, fetchPageData]);

  useEffect(() => {
    if (
      Object.keys(channelGroups).length > 0 ||
      hasFetchedChannelGroups.current
    ) {
      return;
    }

    (async () => {
      hasFetchedChannelGroups.current = true;
      try {
        await fetchChannelGroups();
      } catch (error) {
        console.error('Error fetching channel groups:', error);
      }
    })();
  }, [channelGroups, fetchChannelGroups]);

  useEffect(() => {
    if (
      playlists.length > 0 ||
      hasFetchedPlaylists.current ||
      playlistsLoading
    ) {
      return;
    }

    const loadPlaylists = async () => {
      hasFetchedPlaylists.current = true;
      try {
        await fetchPlaylists();
      } catch (error) {
        console.error('Error fetching playlists:', error);
      }
    };

    loadPlaylists();
  }, [playlists, fetchPlaylists, playlistsLoading]);

  useEffect(() => {
    const startItem = pagination.pageIndex * pagination.pageSize + 1;
    const endItem = Math.min(
      (pagination.pageIndex + 1) * pagination.pageSize,
      totalCount
    );
    setPaginationString(`${startItem} to ${endItem} of ${totalCount}`);
  }, [pagination.pageIndex, pagination.pageSize, totalCount]);

  // Filter-options describe matches, not validity. Keep an intentional zero-
  // result selection until the user changes it or explicitly clears filters.

  return (
    <Box ref={paneRef} className="workspace-table-content">
      <Flex
        className="workspace-table-title"
        style={{ display: 'flex', alignItems: 'center', paddingBottom: 12 }}
        gap={15}
      >
        <Text
          w={88}
          style={{
            fontFamily: 'Inter, sans-serif',
            fontWeight: 500,
            fontSize: '20px',
            lineHeight: '24px',
            letterSpacing: '-0.3px',
            marginBottom: 0,
          }}
        >
          Streams
        </Text>
        <Text
          className="workspace-target-context"
          size="xs"
          truncate
          style={{ minWidth: 0, flex: 1 }}
          title={targetChannelName}
        >
          {targetChannelId
            ? `Link to: ${targetChannelName ?? `Channel ${targetChannelId}`}`
            : 'Choose a channel to link streams'}
        </Text>
      </Flex>

      <Paper
        style={{
          height:
            'calc(var(--app-content-height, 100vh) - var(--workspace-navigation-height, 0px) - 60px)',
          display: 'flex',
          flexDirection: 'column',
          backgroundColor: '#27272A',
        }}
      >
        {/* Top toolbar with Remove, Assign, Auto-match, and Add buttons */}
        <Flex
          justify="space-between"
          align="center"
          wrap="nowrap"
          className="workspace-toolbar"
          style={{ padding: 6 }}
          gap={6}
        >
          <Flex gap={6} wrap="nowrap" style={{ flexShrink: 0 }}>
            <Tooltip
              label="Add selected stream(s) to the target channel"
              openDelay={500}
            >
              <Button
                aria-label="Link selected streams"
                loading={linking}
                variant={
                  selectedStreamIds.length > 0 && targetChannelId
                    ? 'light'
                    : 'default'
                }
                size="xs"
                onClick={handleAddStreamsToChannel}
                p={5}
                color={
                  selectedStreamIds.length > 0 && targetChannelId
                    ? theme.tailwind.green[5]
                    : undefined
                }
                style={
                  selectedStreamIds.length > 0 && targetChannelId
                    ? {
                        borderWidth: '1px',
                        borderColor: theme.tailwind.green[5],
                        color: 'white',
                      }
                    : undefined
                }
                disabled={!(selectedStreamIds.length > 0 && targetChannelId)}
              >
                <ListPlus size={18} />
              </Button>
            </Tooltip>

            <Tooltip
              label={`Create channels from ${selectedStreamIds.length} stream(s)`}
              openDelay={500}
            >
              <Button
                aria-label="Create channels from selected streams"
                variant="default"
                size="xs"
                onClick={createChannelsFromSelection}
                p={5}
                disabled={selectedStreamIds.length == 0}
              >
                <SquarePlus size={18} />
              </Button>
            </Tooltip>
          </Flex>

          <Flex gap={6} wrap="nowrap" style={{ flexShrink: 0 }}>
            <Menu
              shadow="md"
              width={280}
              opened={filtersOpened}
              onChange={setFiltersOpened}
              closeOnItemClick={false}
            >
              <MenuTarget>
                <Tooltip label="Filters" openDelay={500}>
                  <Button
                    aria-label="Stream filters"
                    size="xs"
                    variant="default"
                    p={5}
                  >
                    <Filter size={18} />
                  </Button>
                </Tooltip>
              </MenuTarget>

              <MenuDropdown>
                {filtersOpened && (
                  <Box p="xs">
                    <Stack gap="xs">
                      {columnVisibility.name === false &&
                        renderHeaderCell({ id: 'name' })}
                      {(mobileRows || columnVisibility.group === false) &&
                        renderHeaderCell({ id: 'group', inPopover: true })}
                      {(mobileRows || columnVisibility.m3u === false) &&
                        renderHeaderCell({ id: 'm3u', inPopover: true })}
                      {columnVisibility.tvg_id === false &&
                        renderHeaderCell({ id: 'tvg_id' })}
                      <NativeSelect
                        aria-label="Sort streams"
                        value={`${sorting[0]?.id ?? 'name'}:${sorting[0]?.desc ? 'desc' : 'asc'}`}
                        onChange={(e) => {
                          const [id, direction] =
                            e.currentTarget.value.split(':');
                          setSorting([{ id, desc: direction === 'desc' }]);
                        }}
                        data={['name', 'group', 'm3u', 'tvg_id'].flatMap(
                          (id) => [
                            { value: `${id}:asc`, label: `${id} ascending` },
                            { value: `${id}:desc`, label: `${id} descending` },
                          ]
                        )}
                      />
                      <Button
                        variant="default"
                        onClick={() => setFilters(DEFAULT_STREAMS_FILTERS)}
                      >
                        Clear filters
                      </Button>
                    </Stack>
                  </Box>
                )}
                <MenuItem
                  onClick={toggleUnassignedOnly}
                  leftSection={
                    filters.unassigned === true ? (
                      <SquareCheck size={18} />
                    ) : (
                      <Square size={18} />
                    )
                  }
                >
                  <Text size="xs">Only Unassociated</Text>
                </MenuItem>
                <MenuItem
                  onClick={toggleHideStale}
                  leftSection={
                    filters.hide_stale === true ? (
                      <SquareCheck size={18} />
                    ) : (
                      <Square size={18} />
                    )
                  }
                >
                  <Text size="xs">Hide Stale</Text>
                </MenuItem>
                <MenuItem
                  onClick={toggleCatchupOnly}
                  leftSection={
                    filters.is_catchup === true ? (
                      <SquareCheck size={18} />
                    ) : (
                      <Square size={18} />
                    )
                  }
                >
                  <Text size="xs">Only Catch-up</Text>
                </MenuItem>
              </MenuDropdown>
            </Menu>

            <Tooltip label="Create a new custom stream" openDelay={500}>
              <Button
                aria-label="Create custom stream"
                variant="light"
                size="xs"
                onClick={() => editStream()}
                p={5}
                color={theme.tailwind.green[5]}
                style={{
                  borderWidth: '1px',
                  borderColor: theme.tailwind.green[5],
                  color: 'white',
                }}
              >
                <SquarePlus size={18} />
              </Button>
            </Tooltip>

            <Tooltip label="Delete selected stream(s)" openDelay={500}>
              <Button
                aria-label="Delete selected streams"
                variant="default"
                size="xs"
                onClick={handleDeleteStreams}
                disabled={selectedStreamIds.length == 0}
                p={5}
              >
                <SquareMinus size={18} />
              </Button>
            </Tooltip>

            <Menu shadow="md" width={200}>
              <MenuTarget>
                <Tooltip label="Table Settings" openDelay={500}>
                  <ActionIcon
                    aria-label="Stream table settings"
                    variant="default"
                    size={30}
                  >
                    <EllipsisVertical size={18} />
                  </ActionIcon>
                </Tooltip>
              </MenuTarget>

              <MenuDropdown>
                {!mobileRows && (
                  <>
                    <MenuLabel>Toggle Columns</MenuLabel>
                    <MenuItem
                      onClick={() => toggleColumnVisibility('name')}
                      leftSection={
                        columnVisibility.name !== false ? (
                          <Eye size={18} />
                        ) : (
                          <EyeOff size={18} />
                        )
                      }
                    >
                      <Text size="xs">Name</Text>
                    </MenuItem>
                    <MenuItem
                      onClick={() => toggleColumnVisibility('group')}
                      leftSection={
                        columnVisibility.group !== false ? (
                          <Eye size={18} />
                        ) : (
                          <EyeOff size={18} />
                        )
                      }
                    >
                      <Text size="xs">Group</Text>
                    </MenuItem>
                    <MenuItem
                      onClick={() => toggleColumnVisibility('m3u')}
                      leftSection={
                        columnVisibility.m3u !== false ? (
                          <Eye size={18} />
                        ) : (
                          <EyeOff size={18} />
                        )
                      }
                    >
                      <Text size="xs">M3U</Text>
                    </MenuItem>
                    <MenuItem
                      onClick={() => toggleColumnVisibility('tvg_id')}
                      leftSection={
                        columnVisibility.tvg_id !== false ? (
                          <Eye size={18} />
                        ) : (
                          <EyeOff size={18} />
                        )
                      }
                    >
                      <Text size="xs">TVG-ID</Text>
                    </MenuItem>
                    <MenuItem
                      onClick={() => toggleColumnVisibility('stats')}
                      leftSection={
                        columnVisibility.stats !== false ? (
                          <Eye size={18} />
                        ) : (
                          <EyeOff size={18} />
                        )
                      }
                    >
                      <Text size="xs">Stats</Text>
                    </MenuItem>
                    <MenuDivider />
                    <MenuItem
                      onClick={resetColumnVisibility}
                      leftSection={<RotateCcw size={18} />}
                    >
                      <Text size="xs">Reset to Default</Text>
                    </MenuItem>
                    <MenuDivider />
                    <MenuLabel>Row density</MenuLabel>
                  </>
                )}
                {mobileRows && <MenuLabel>Row density</MenuLabel>}
                {['compact', 'default', 'large'].map((density) => (
                  <MenuItem
                    key={density}
                    onClick={() => table.setTableSize(density)}
                    leftSection={
                      table.tableSize === density ? (
                        <SquareCheck size={16} />
                      ) : (
                        <Square size={16} />
                      )
                    }
                  >
                    {density[0].toUpperCase() + density.slice(1)} rows
                  </MenuItem>
                ))}
              </MenuDropdown>
            </Menu>
          </Flex>
        </Flex>

        {hasStreams === false && (
          <Center style={{ paddingTop: 20 }}>
            <Card
              shadow="sm"
              padding="lg"
              radius="md"
              withBorder
              style={{
                backgroundColor: '#222',
                borderColor: '#444',
                textAlign: 'center',
                width: '400px',
              }}
            >
              <Stack align="center">
                <Title order={3} style={{ color: '#d4d4d8' }}>
                  Getting started
                </Title>
                <Text size="sm" color="dimmed">
                  In order to get started, add your M3U or start <br />
                  adding custom streams.
                </Text>
                {getFilterParams(filters).toString() && (
                  <Button
                    variant="default"
                    onClick={() => setFilters(DEFAULT_STREAMS_FILTERS)}
                  >
                    Clear filters
                  </Button>
                )}
                <Button
                  variant="default"
                  radius="md"
                  size="md"
                  onClick={() => navigate('/sources')}
                  style={{
                    backgroundColor: '#444',
                    color: '#d4d4d8',
                    border: '1px solid #666',
                  }}
                >
                  Add M3U
                </Button>
                <Divider label="or" labelPosition="center" color="gray" />
                <Button
                  variant="default"
                  radius="md"
                  size="md"
                  onClick={() => editStream()}
                  style={{
                    backgroundColor: '#333',
                    color: '#d4d4d8',
                    border: '1px solid #666',
                  }}
                >
                  Add Individual Stream
                </Button>
              </Stack>
            </Card>
          </Center>
        )}
        {hasStreams !== false && (
          <Box
            style={{
              display: 'flex',
              flexDirection: 'column',
              flex: 1,
              minHeight: 0,
            }}
          >
            <Box
              ref={tableScrollRef}
              style={{
                flex: 1,
                minHeight: 0,
                position: 'relative',
                overflowY: 'hidden',
                overflowX: 'auto',
                border: 'solid 1px rgb(68,68,68)',
                borderRadius: 'var(--mantine-radius-default)',
              }}
            >
              <LoadingOverlay visible={isLoading} />
              {queryError && (
                <Alert
                  color="red"
                  className="workspace-query-error"
                  title="Streams could not be loaded"
                >
                  Existing rows and selection are unchanged.
                  <Button
                    size="xs"
                    variant="default"
                    onClick={() => fetchPageData()}
                  >
                    Retry streams
                  </Button>
                </Alert>
              )}
              {!isLoading && !queryError && data.length === 0 && (
                <Box role="status" className="workspace-empty">
                  <Text size="sm">No streams match the current filters.</Text>
                  <Button
                    size="xs"
                    variant="default"
                    onClick={() => setFilters(DEFAULT_STREAMS_FILTERS)}
                  >
                    Clear stream filters
                  </Button>
                </Box>
              )}
              <CustomTable table={table} />
            </Box>

            <Box
              style={{
                position: 'sticky',
                flexShrink: 0,
                bottom: 0,
                zIndex: 3,
                backgroundColor: '#27272A',
              }}
            >
              <Group
                className="workspace-pagination"
                gap={5}
                justify="center"
                style={{
                  padding: 8,
                  borderTop: '1px solid #666',
                }}
              >
                <Text size="xs">Page Size</Text>
                <NativeSelect
                  aria-label="Streams page size"
                  size="xxs"
                  value={pagination.pageSize}
                  data={['25', '50', '100', '250', '500']}
                  onChange={onPageSizeChange}
                  style={{ paddingRight: 20 }}
                />
                <Pagination
                  total={pageCount}
                  value={pagination.pageIndex + 1}
                  onChange={onPageIndexChange}
                  size="xs"
                  withEdges
                  style={{ paddingRight: 20 }}
                />
                <Text size="xs">{paginationString}</Text>
                <span
                  className="mantine-visually-hidden"
                  aria-live="polite"
                  data-selection-count={selectedStreamIds.length}
                >
                  {selectedStreamIds.length > 0
                    ? `${selectedStreamIds.length} streams selected`
                    : ''}
                </span>
              </Group>
            </Box>
          </Box>
        )}
      </Paper>
      <StreamForm
        stream={stream}
        isOpen={modalOpen}
        onClose={closeStreamForm}
      />

      {/* Bulk Channel Creation Modal */}
      <CreateChannelModal
        opened={channelNumberingModalOpen}
        onClose={() => setChannelNumberingModalOpen(false)}
        mode={numberingMode}
        onModeChange={handleBulkNumberingModeChange}
        numberValue={customStartNumber}
        onNumberValueChange={setCustomStartNumber}
        rememberChoice={rememberChoice}
        onRememberChoiceChange={setRememberChoice}
        onConfirm={handleChannelNumberingConfirm}
        isBulk={true}
        streamCount={selectedStreamIds.length}
        selectedProfileIds={bulkSelectedProfileIds}
        onProfileIdsChange={setBulkSelectedProfileIds}
        channelProfiles={channelProfiles ? Object.values(channelProfiles) : []}
      />

      {/* Single Channel Creation Modal */}
      <CreateChannelModal
        opened={singleChannelModalOpen}
        onClose={() => setSingleChannelModalOpen(false)}
        mode={singleChannelMode}
        onModeChange={handleSingleNumberingModeChange}
        numberValue={specificChannelNumber}
        onNumberValueChange={setSpecificChannelNumber}
        rememberChoice={rememberSingleChoice}
        onRememberChoiceChange={setRememberSingleChoice}
        onConfirm={handleSingleChannelNumberingConfirm}
        isBulk={false}
        streamName={currentStreamForChannel?.name}
        selectedProfileIds={singleSelectedProfileIds}
        onProfileIdsChange={setSingleSelectedProfileIds}
        channelProfiles={channelProfiles ? Object.values(channelProfiles) : []}
      />

      <ConfirmationDialog
        opened={confirmDeleteOpen}
        onClose={() => setConfirmDeleteOpen(false)}
        onConfirm={() =>
          isBulkDelete
            ? executeDeleteStreams()
            : executeDeleteStream(deleteTarget)
        }
        title={`Confirm ${isBulkDelete ? 'Bulk ' : ''}Stream Deletion`}
        message={
          isBulkDelete ? (
            `Are you sure you want to delete ${selectedStreamIds.length} stream${selectedStreamIds.length !== 1 ? 's' : ''}? This action cannot be undone.`
          ) : streamToDelete ? (
            <div style={{ whiteSpace: 'pre-line' }}>
              {`Are you sure you want to delete the following stream?

Name: ${streamToDelete.name}
${streamToDelete.channel_group ? `Group: ${channelGroups[streamToDelete.channel_group]?.name || 'Unknown'}` : ''}
${streamToDelete.m3u_account ? `M3U Account: ${playlists.find((p) => p.id === streamToDelete.m3u_account)?.name || 'Unknown'}` : ''}

This action cannot be undone.`}
            </div>
          ) : (
            'Are you sure you want to delete this stream? This action cannot be undone.'
          )
        }
        confirmLabel="Delete"
        cancelLabel="Cancel"
        actionKey={isBulkDelete ? 'delete-streams' : 'delete-stream'}
        onSuppressChange={suppressWarning}
        loading={deleting}
        size="md"
      />
    </Box>
  );
};

export default StreamsTable;

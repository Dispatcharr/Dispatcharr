import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  closestCenter,
  DndContext,
  KeyboardSensor,
  MouseSensor,
  TouchSensor,
  useSensor,
  useSensors,
} from '@dnd-kit/core';
import {
  SortableContext,
  sortableKeyboardCoordinates,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import useChannelsStore from '../../store/channels';
import ChannelForm from '../forms/Channel';
import ChannelBatchForm from '../forms/ChannelBatch';
import RecordingForm from '../forms/Recording';
import { copyToClipboard, useDebounce } from '../../utils';
import useVideoStore from '../../store/useVideoStore';
import useSettingsStore from '../../store/settings';
import {
  ArrowDownWideNarrow,
  ArrowUp,
  ArrowDown,
  ArrowUpDown,
  ArrowUpNarrowWide,
  ChevronDown,
  CirclePlay,
  Copy,
  EllipsisVertical,
  EyeOff,
  Pencil,
  ScanEye,
  ScreenShare,
  Scroll,
  Search,
  SquareMinus,
  SquarePen,
  Tv2,
} from 'lucide-react';
import {
  listOverriddenFields,
  requeryChannels,
} from '../../utils/forms/ChannelUtils.js';
import { buildLiveStreamUrl } from '../../utils/components/FloatingVideoUtils.js';
import {
  ActionIcon,
  Alert,
  Box,
  Button,
  Center,
  Flex,
  Group,
  LoadingOverlay,
  Menu,
  MenuDropdown,
  MenuItem,
  MenuTarget,
  MultiSelect,
  NativeSelect,
  NumberInput,
  Pagination,
  Paper,
  Popover,
  PopoverDropdown,
  PopoverTarget,
  Select,
  Stack,
  Switch,
  Text,
  TextInput,
  Tooltip,
  useMantineTheme,
} from '@mantine/core';
import './table.css';
import useChannelsTableStore from '../../store/channelsTable';
import ChannelTableStreams from './ChannelTableStreams';
import CatchupIndicator from '../CatchupIndicator';
import LazyLogo from '../LazyLogo';
import useBrowserStorage from '../../hooks/useBrowserStorage';
import useContainerWidth from '../../hooks/useContainerWidth';
import { useMediaQuery } from '@mantine/hooks';
import useEPGsStore from '../../store/epgs';
import { useChannelLogoSelection } from '../../hooks/useSmartLogos';
import { CustomTable } from './CustomTable';
import { useTable } from './CustomTable/useTable';
import ChannelsTableOnboarding from './ChannelsTable/ChannelsTableOnboarding';
import ChannelTableHeader from './ChannelsTable/ChannelTableHeader';
import useOutputProfilesStore from '../../store/outputProfiles';
import {
  EditableEPGCell,
  EditableGroupCell,
  EditableLogoCell,
  EditableNumberCell,
  EditableTextCell,
} from './ChannelsTable/EditableCell';
import useWarningsStore from '../../store/warnings';
import ConfirmationDialog from '../ConfirmationDialog';
import useAuthStore from '../../store/auth';
import { OUTPUT_FORMAT_OPTIONS, USER_LEVELS } from '../../constants';
import {
  buildEPGUrl,
  buildFetchParams,
  buildHDHRUrl,
  buildM3UUrl,
  deleteChannel,
  deleteChannels,
  epgUrlBase,
  getAllChannelIds,
  hdhrUrlBase,
  m3uUrlBase,
  queryChannels,
  reorderChannel,
  updateProfileChannel,
  updateProfileChannels,
} from '../../utils/tables/ChannelsTableUtils.js';

const flexibleColumns = [
  {
    id: 'channel_number',
    size: 40,
    minRatio: 30 / 640,
    maxRatio: 100 / 640,
  },
  { id: 'name', size: 240, minRatio: 100 / 640 },
  { id: 'epg', size: 180, minRatio: 120 / 640 },
  {
    id: 'channel_group',
    size: 180,
    minRatio: 120 / 640,
    maxRatio: 300 / 640,
  },
];

const defaultColumnSizing = Object.fromEntries(
  flexibleColumns.map(({ id, size }) => [id, size])
);

const ChannelEnabledSwitch = React.memo(({ rowId, selectedProfileId }) => {
  // Directly extract the channels set once to avoid re-renders on every change.
  const isEnabled = useChannelsStore(
    useCallback(
      (state) =>
        selectedProfileId === '0' ||
        state.profiles[selectedProfileId]?.channels.has(rowId),
      [rowId, selectedProfileId]
    )
  );

  const handleToggle = () => {
    const selectedTableIds =
      useChannelsTableStore.getState().selectedChannelIds;
    if (selectedTableIds.length > 1) {
      updateProfileChannels(selectedTableIds, selectedProfileId, !isEnabled);
    } else {
      updateProfileChannel(rowId, selectedProfileId, !isEnabled);
    }
  };

  return (
    <Center style={{ width: '100%' }}>
      <Switch
        aria-label={`Enable channel ${rowId} in selected profile`}
        size="xs"
        checked={isEnabled}
        onChange={handleToggle}
        disabled={selectedProfileId === '0'}
      />
    </Center>
  );
});

const ChannelRowActions = React.memo(
  ({
    theme,
    row,
    table,
    editChannel,
    deleteChannel,
    handleWatchStream,
    createRecording,
    getChannelURL,
    onOpenStreams,
    narrow = false,
    onMove,
  }) => {
    const channelId = row.original.id;
    const [menuOpened, setMenuOpened] = useState(false);

    const authUser = useAuthStore((s) => s.user);

    const onEdit = () => editChannel(row.original);
    const onDelete = () => deleteChannel(channelId);
    const onPreview = () => handleWatchStream(row.original);
    const onRecord = () => createRecording(row.original);

    const iconSize = 28;

    return (
      <Box style={{ width: '100%', justifyContent: 'left' }}>
        <Center>
          {!narrow && (
            <ActionIcon
              aria-label="Edit channel"
              size={iconSize}
              variant="transparent"
              color={theme.tailwind.yellow[3]}
              onClick={onEdit}
              disabled={authUser.user_level != USER_LEVELS.ADMIN}
            >
              <SquarePen size={16} />
            </ActionIcon>
          )}

          {!narrow && (
            <ActionIcon
              aria-label="Delete channel"
              size={iconSize}
              variant="transparent"
              color={theme.tailwind.red[6]}
              onClick={onDelete}
              disabled={authUser.user_level != USER_LEVELS.ADMIN}
            >
              <SquareMinus size={16} />
            </ActionIcon>
          )}

          {!narrow && (
            <ActionIcon
              aria-label="Preview channel"
              size={iconSize}
              variant="transparent"
              color={theme.tailwind.green[5]}
              onClick={onPreview}
            >
              <CirclePlay size={16} />
            </ActionIcon>
          )}

          {menuOpened ? (
            <Menu opened onChange={setMenuOpened}>
              <MenuTarget>
                <ActionIcon
                  aria-label="More channel actions"
                  variant="transparent"
                  size={iconSize}
                >
                  <EllipsisVertical size="18" />
                </ActionIcon>
              </MenuTarget>

              <MenuDropdown>
                {onOpenStreams && (
                  <MenuItem onClick={onOpenStreams}>Link streams</MenuItem>
                )}
                {narrow && (
                  <>
                    <MenuItem
                      onClick={onEdit}
                      disabled={authUser.user_level !== USER_LEVELS.ADMIN}
                    >
                      Edit channel
                    </MenuItem>
                    <MenuItem
                      onClick={onDelete}
                      disabled={authUser.user_level !== USER_LEVELS.ADMIN}
                      color="red"
                    >
                      Delete channel
                    </MenuItem>
                    <MenuItem onClick={onPreview}>Preview channel</MenuItem>
                  </>
                )}
                {onMove && (
                  <>
                    <MenuItem
                      onClick={() => onMove(row.id, -1)}
                      disabled={row.index < 2}
                    >
                      Move before previous channel
                    </MenuItem>
                    <MenuItem
                      onClick={() => onMove(row.id, 1)}
                      disabled={
                        row.index === table.getRowModel().rows.length - 1
                      }
                    >
                      Move after next channel
                    </MenuItem>
                  </>
                )}
                <MenuItem
                  leftSection={<Copy size="14" />}
                  onClick={() => copyToClipboard(getChannelURL(row.original))}
                >
                  <Text size="xs">Copy URL</Text>
                </MenuItem>
                <MenuItem
                  onClick={onRecord}
                  disabled={authUser.user_level != USER_LEVELS.ADMIN}
                  leftSection={
                    <div
                      style={{
                        borderRadius: '50%',
                        width: '10px',
                        height: '10px',
                        display: 'flex',
                        backgroundColor: 'red',
                      }}
                    ></div>
                  }
                >
                  <Text size="xs">Record</Text>
                </MenuItem>
              </MenuDropdown>
            </Menu>
          ) : (
            <ActionIcon
              aria-label="More channel actions"
              variant="transparent"
              size={iconSize}
              onClick={() => setMenuOpened(true)}
            >
              <EllipsisVertical size="18" />
            </ActionIcon>
          )}
        </Center>
      </Box>
    );
  }
);

const ChannelsTable = ({ onReady, onOpenStreams }) => {
  const linkedTableRef = useRef(null);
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
  // EPG data lookup
  const tvgsById = useEPGsStore((s) => s.tvgsById);
  const epgs = useEPGsStore((s) => s.epgs);
  const tvgsLoaded = useEPGsStore((s) => s.tvgsLoaded);
  const hasUnassignedEPGChannels = useChannelsTableStore(
    (s) => s.hasUnassignedEPGChannels
  );

  // Get channel logos for logo selection
  const { ensureLogosLoaded } = useChannelLogoSelection();

  const theme = useMantineTheme();
  const authUser = useAuthStore((s) => s.user);
  const channelGroups = useChannelsStore((s) => s.channelGroups);
  const hasSignaledReady = useRef(false);
  const hasAttemptedChannelRepair = useRef(false);

  /**
   * STORES
   */

  // store/channelsTable
  const rawChannels = useChannelsTableStore((s) => s.channels);
  // Drop nullish entries so a bad row can't crash row rendering.
  const data = useMemo(
    () =>
      rawChannels.some((c) => !c) ? rawChannels.filter(Boolean) : rawChannels,
    [rawChannels]
  );
  const channelNumberDigits = useMemo(
    () =>
      Math.max(
        3,
        ...data.map(
          (channel) =>
            String(
              channel.effective_channel_number ?? channel.channel_number ?? ''
            ).length
        )
      ),
    [data]
  );
  const pageCount = useChannelsTableStore((s) => s.pageCount);

  const rowClassMap = useMemo(() => {
    const map = {};
    for (const channel of data) {
      const hasStreams = channel.streams?.length > 0;
      if (!hasStreams) {
        map[channel.id] = 'no-streams-row';
      } else if (channel.streams?.some((s) => s.is_stale)) {
        map[channel.id] = 'has-stale-streams-row';
      }
    }
    return map;
  }, [data]);
  const setSelectedChannelIds = useChannelsTableStore(
    (s) => s.setSelectedChannelIds
  );
  const setExpandedChannelId = useChannelsTableStore(
    (s) => s.setExpandedChannelId
  );
  const pagination = useChannelsTableStore((s) => s.pagination);
  const setPagination = useChannelsTableStore((s) => s.setPagination);
  const sorting = useChannelsTableStore((s) => s.sorting);
  const isGroupOrder =
    sorting[0]?.id === 'channel_group' || sorting[0]?.id === 'group_order';
  const groupRankSignature = useMemo(() => {
    if (!isGroupOrder) return '';
    return Object.values(channelGroups)
      .filter((group) => group.sort_order != null)
      .map((group) => `${group.id}:${group.sort_order}`)
      .sort()
      .join(',');
  }, [isGroupOrder, channelGroups]);
  const prevGroupOrderRef = useRef({
    isGroupOrder,
    signature: groupRankSignature,
  });
  const setSorting = useChannelsTableStore((s) => s.setSorting);
  const totalCount = useChannelsTableStore((s) => s.totalCount);
  const allRowIds = useChannelsTableStore((s) => s.allQueryIds);
  const setAllRowIds = useChannelsTableStore((s) => s.setAllQueryIds);
  // store/channels
  const hasChannels = useChannelsStore((s) => s.channelIds.length > 0);
  const profiles = useChannelsStore((s) => s.profiles);
  const selectedProfileId = useChannelsStore((s) => s.selectedProfileId);
  const [, setTablePrefs] = useBrowserStorage('channel-table-prefs', {
    pageSize: 50,
  });

  // store/settings
  const env_mode = useSettingsStore((s) => s.environment.env_mode);
  const outputProfiles = useOutputProfilesStore((s) => s.profiles);
  const showVideo = useVideoStore((s) => s.showVideo);

  // store/warnings
  const isWarningSuppressed = useWarningsStore((s) => s.isWarningSuppressed);
  const suppressWarning = useWarningsStore((s) => s.suppressWarning);
  const getActionPreference = useWarningsStore((s) => s.getActionPreference);

  /**
   * useState
   */
  const [channel, setChannel] = useState(null);
  const [channelModalOpen, setChannelModalOpen] = useState(false);
  const [channelBatchModalOpen, setChannelBatchModalOpen] = useState(false);
  const [recordingModalOpen, setRecordingModalOpen] = useState(false);
  const DEFAULT_CHANNELS_FILTERS = {
    name: '',
    channel_group: '',
    epg: '',
    showDisabled: true,
    showOnlyStreamlessChannels: false,
    showOnlyStaleChannels: false,
    showOnlyOverriddenChannels: false,
    showOnlyCatchupChannels: false,
    visibilityFilter: 'active',
  };
  const [tableFilters, setTableFilters] = useBrowserStorage(
    'channels-table-filters',
    DEFAULT_CHANNELS_FILTERS,
    { storage: 'session' }
  );
  const {
    showDisabled,
    showOnlyStreamlessChannels,
    showOnlyStaleChannels,
    showOnlyOverriddenChannels,
    showOnlyCatchupChannels,
    visibilityFilter,
  } = tableFilters;
  // Column filters used by debounce / header inputs (subset of tableFilters)
  const filters = useMemo(
    () => ({
      name: tableFilters.name,
      channel_group: tableFilters.channel_group,
      epg: tableFilters.epg,
    }),
    [tableFilters.name, tableFilters.channel_group, tableFilters.epg]
  );
  const setFilters = (updater) => {
    setTableFilters((prev) => {
      const nextColumnFilters =
        typeof updater === 'function'
          ? updater({
              name: prev.name,
              channel_group: prev.channel_group,
              epg: prev.epg,
            })
          : updater;
      return { ...prev, ...nextColumnFilters };
    });
  };
  const setShowDisabled = (value) =>
    setTableFilters((prev) => ({ ...prev, showDisabled: value }));
  const setShowOnlyStreamlessChannels = (value) =>
    setTableFilters((prev) => ({
      ...prev,
      showOnlyStreamlessChannels: value,
    }));
  const setShowOnlyStaleChannels = (value) =>
    setTableFilters((prev) => ({ ...prev, showOnlyStaleChannels: value }));
  const setShowOnlyOverriddenChannels = (value) =>
    setTableFilters((prev) => ({
      ...prev,
      showOnlyOverriddenChannels: value,
    }));
  const setShowOnlyCatchupChannels = (value) =>
    setTableFilters((prev) => ({ ...prev, showOnlyCatchupChannels: value }));
  const setVisibilityFilter = (value) =>
    setTableFilters((prev) => ({ ...prev, visibilityFilter: value }));

  const [paginationString, setPaginationString] = useState('');
  const [isLoading, setIsLoading] = useState(true);
  const [queryError, setQueryError] = useState(false);

  const [hdhrUrl, setHDHRUrl] = useState(hdhrUrlBase);
  const [outputLink, setOutputLink] = useState(null);
  const [hdhrOutputProfileId, setHdhrOutputProfileId] = useState('');
  const [epgUrl, setEPGUrl] = useState(epgUrlBase);
  const [m3uUrl, setM3UUrl] = useState(m3uUrlBase);

  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [isBulkDelete, setIsBulkDelete] = useState(false);
  const [channelToDelete, setChannelToDelete] = useState(null);
  const [deleting, setDeleting] = useState(false);

  const hasFetchedData = useRef(false);
  const fetchVersionRef = useRef(0); // Track fetch version to prevent stale updates
  const lastFetchParamsRef = useRef(null); // Track last fetch params to prevent duplicate requests
  const fetchInProgressRef = useRef(false); // Track if a fetch is currently in progress
  const tableScrollRef = useRef(null);

  // Drag-and-drop sensors
  const sensors = useSensors(
    useSensor(MouseSensor, {
      activationConstraint: {
        distance: 8, // Require 8px movement before dragging starts
      },
    }),
    useSensor(TouchSensor, {
      activationConstraint: { delay: 250, tolerance: 8 },
    }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })
  );

  // Column sizing state for resizable columns.
  const [columnSizing, setColumnSizing] = useBrowserStorage(
    'channels-table-column-sizing',
    defaultColumnSizing
  );

  const resetColumnSizing = useCallback(() => {
    setColumnSizing({ ...defaultColumnSizing });
    setSorting([{ id: 'channel_number', desc: false }]);
  }, [setColumnSizing, setSorting]);
  const [columnVisibility, setColumnVisibility] = useBrowserStorage(
    'channels-table-column-visibility',
    { epg: true, channel_group: true, logo: true }
  );
  const pairedColumnSizing = useMemo(
    () => flexibleColumns.filter(({ id }) => columnVisibility[id] !== false),
    [columnVisibility]
  );
  const isUnlocked = useChannelsTableStore((s) => s.isUnlocked);
  const rowPresentationKey = useMemo(
    () => ({}),
    [
      compactActions,
      isUnlocked,
      isGroupOrder,
      selectedProfileId,
      tvgsById,
      epgs,
      tvgsLoaded,
      channelGroups,
    ]
  );

  // M3U and EPG URL configuration state
  const [m3uParams, setM3uParams] = useState({
    cachedlogos: true,
    direct: false,
    tvg_id_source: 'channel_number',
    output_format: '',
    output_profile: '',
  });
  const [epgParams, setEpgParams] = useState({
    cachedlogos: true,
    tvg_id_source: 'channel_number',
    days: 0,
    prev_days: 0,
  });

  /**
   * Derived variables
   */
  const groupOptions = Object.values(channelGroups)
    .filter((group) => group.hasChannels)
    .map((group) => group.name)
    .sort((a, b) => a.localeCompare(b));

  const epgOptions = Object.values(epgs)
    .filter((epg) => epg.is_active && epg.has_channels)
    .map((epg) => epg.name)
    .sort((a, b) => a.localeCompare(b));
  // Only show 'No EPG' if there are channels without an EPG assigned
  const epgSelectOptions = [
    ...(hasUnassignedEPGChannels ? [{ value: 'null', label: 'No EPG' }] : []),
    ...epgOptions.map((opt) => ({ value: opt, label: opt })),
  ];
  const debouncedFilters = useDebounce(filters, 500, () => {
    setPagination({
      ...pagination,
      pageIndex: 0,
    });
  });

  const channelsTableLength =
    Object.keys(data).length > 0 || hasFetchedData.current
      ? Object.keys(data).length
      : undefined;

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
  }, [channelsTableLength, hasChannels]);

  /**
   * Functions
   */
  const handleFetchSuccess = useCallback(
    (ids) => {
      setTablePrefs((prev) => ({ ...prev, pageSize: pagination.pageSize }));
      setAllRowIds(ids);
      hasFetchedData.current = true;
      if (!hasSignaledReady.current && onReady && tvgsLoaded) {
        hasSignaledReady.current = true;
        onReady();
      }
    },
    [pagination.pageSize, setTablePrefs, setAllRowIds, onReady, tvgsLoaded]
  );

  const fetchData = useCallback(
    async ({ force = false } = {}) => {
      const params = buildFetchParams({
        pagination,
        sorting,
        debouncedFilters,
        selectedProfileId,
        showDisabled,
        showOnlyStreamlessChannels,
        showOnlyStaleChannels,
        showOnlyOverriddenChannels,
        visibilityFilter,
        showOnlyCatchupChannels,
      });
      const paramsString = params.toString();

      if (
        !force &&
        fetchInProgressRef.current &&
        lastFetchParamsRef.current === paramsString
      )
        return;

      const currentFetchVersion = ++fetchVersionRef.current;
      lastFetchParamsRef.current = paramsString;
      fetchInProgressRef.current = true;
      setIsLoading(true);
      setQueryError(false);

      try {
        const [result, ids] = await Promise.all([
          queryChannels(params),
          getAllChannelIds(params),
        ]);
        if (currentFetchVersion !== fetchVersionRef.current) return;
        if (!Array.isArray(result?.results) || !Array.isArray(ids)) {
          setQueryError(true);
        } else {
          handleFetchSuccess(ids);
        }
        fetchInProgressRef.current = false;
        setIsLoading(false);
      } catch (error) {
        if (currentFetchVersion !== fetchVersionRef.current) return;
        fetchInProgressRef.current = false;
        setIsLoading(false);
        console.error('Failed to load channel table:', error);
        setQueryError(true);
      }
    },
    [
      pagination,
      sorting,
      debouncedFilters,
      selectedProfileId,
      showDisabled,
      showOnlyStreamlessChannels,
      showOnlyStaleChannels,
      showOnlyOverriddenChannels,
      visibilityFilter,
      showOnlyCatchupChannels,
      handleFetchSuccess,
    ]
  );

  const stopPropagation = useCallback((e) => {
    e.stopPropagation();
  }, []);

  const handleFilterChange = (e) => {
    const { name, value } = e.target;
    // Then update filters
    setFilters((prev) => ({
      ...prev,
      [name]: value,
    }));
  };

  const handleGroupChange = (value) => {
    // Then update filters
    setFilters((prev) => ({
      ...prev,
      channel_group: value ? value : '',
    }));
  };

  const handleEPGChange = (value) => {
    // Map 'null' (string) back to 'null' for backend, but keep UI label correct
    const processedValue = value
      ? value.map((v) => (v === 'null' ? 'null' : v))
      : '';
    setFilters((prev) => ({
      ...prev,
      epg: processedValue,
    }));
  };

  const editChannel = useCallback(async (ch = null, opts = {}) => {
    if (opts.forceAdd) {
      setChannel(null);
      setChannelModalOpen(true);
      return;
    }
    const currentSelection =
      useChannelsTableStore.getState().selectedChannelIds;
    console.log('editChannel called with:', { ch, currentSelection });

    if (currentSelection.length > 1) {
      setChannelBatchModalOpen(true);
    } else {
      let channelToEdit = ch;
      if (!channelToEdit && currentSelection.length === 1) {
        const selectedId = currentSelection[0];
        channelToEdit = useChannelsTableStore
          .getState()
          .channels.find((d) => d.id === selectedId);
      }
      setChannel(channelToEdit);
      setChannelModalOpen(true);
    }
  }, []);

  const handleDeleteChannel = async (id) => {
    console.log(`Deleting channel with ID: ${id}`);

    const rows = table.getRowModel().rows;
    const knownChannel = rows.find((row) => row.original.id === id)?.original;

    table.setSelectedTableIds([]);

    if (table.selectedTableIds.length > 0) {
      // Use bulk delete for multiple selections
      setIsBulkDelete(true);
      setChannelToDelete(null);

      if (isWarningSuppressed('delete-channels')) {
        return executeDeleteChannels(
          getActionPreference('delete-channels', 'stopStream', false)
        );
      }

      setConfirmDeleteOpen(true);
      return;
    }

    // Single channel delete
    setIsBulkDelete(false);
    setDeleteTarget(id);
    setChannelToDelete(knownChannel); // Store the channel object for displaying details

    if (isWarningSuppressed('delete-channel')) {
      return executeDeleteChannel(
        id,
        getActionPreference('delete-channel', 'stopStream', false)
      );
    }

    setConfirmDeleteOpen(true);
  };

  const executeDeleteChannel = async (id, stopStream = false) => {
    setDeleting(true);
    try {
      await deleteChannel(id, { stopStream });
      requeryChannels();
    } finally {
      setDeleting(false);
      setConfirmDeleteOpen(false);
    }
  };

  const handleDeleteChannels = async () => {
    if (isWarningSuppressed('delete-channels')) {
      return executeDeleteChannels(
        getActionPreference('delete-channels', 'stopStream', false)
      );
    }

    setIsBulkDelete(true);
    setConfirmDeleteOpen(true);
  };

  const executeDeleteChannels = async (stopStream = false) => {
    setIsLoading(true);
    setDeleting(true);
    try {
      await deleteChannels(table.selectedTableIds, { stopStream });
      await requeryChannels();
      setSelectedChannelIds([]);
      table.setSelectedTableIds([]);
    } finally {
      setDeleting(false);
      setIsLoading(false);
      setConfirmDeleteOpen(false);
    }
  };

  const createRecording = useCallback((channel) => {
    console.log(`Recording channel ID: ${channel.id}`);
    setChannel(channel);
    setRecordingModalOpen(true);
  }, []);

  const getChannelURL = useCallback(
    (channel) => {
      if (!channel || !channel.uuid) {
        console.error('Invalid channel object or missing UUID:', channel);
        return '';
      }

      const path = `/proxy/ts/stream/${channel.uuid}`;
      if (env_mode == 'dev') {
        return `${window.location.protocol}//${window.location.hostname}:5656${path}`;
      }
      return `${window.location.protocol}//${window.location.host}${path}`;
    },
    [env_mode]
  );

  const handleWatchStream = useCallback(
    (channel) => {
      if (!channel || !channel.uuid) return;
      const path = `/proxy/ts/stream/${channel.uuid}`;
      const uri = buildLiveStreamUrl(path);
      let url = `${window.location.protocol}//${window.location.host}${uri}`;
      if (env_mode == 'dev') {
        url = `${window.location.protocol}//${window.location.hostname}:5656${uri}`;
      }
      showVideo(url, 'live', { name: channel.name, channelId: channel.id });
    },
    [env_mode, showVideo]
  );

  const onRowSelectionChange = (newSelection) => {
    setSelectedChannelIds(newSelection);
  };

  const onRowExpansionChange = (expandedIds) => {
    const activeId = useChannelsTableStore.getState().expandedChannelId;
    if (expandedIds.length === 0) {
      if (
        useChannelsTableStore.getState().selectedChannelIds.length === 1 &&
        useChannelsTableStore.getState().selectedChannelIds[0] === activeId
      ) {
        table.updateSelectedTableIds([]);
      }
    }
    setExpandedChannelId(expandedIds.length > 0 ? expandedIds[0] : null);
  };

  const onPageSizeChange = (e) => {
    setPagination({
      ...pagination,
      pageIndex: 0,
      pageSize: e.target.value,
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

  const closeChannelBatchForm = () => {
    setChannelBatchModalOpen(false);
  };

  const closeChannelForm = () => {
    setChannel(null);
    setChannelModalOpen(false);
  };

  const closeRecordingForm = () => {
    // setChannel(null);
    setRecordingModalOpen(false);
  };

  // Example copy URLs
  const copyM3UUrl = async () => {
    await copyToClipboard(buildM3UUrl(m3uParams, m3uUrl), {
      successTitle: 'M3U URL Copied!',
      successMessage: 'The M3U URL has been copied to your clipboard.',
    });
  };

  const copyEPGUrl = async () => {
    await copyToClipboard(buildEPGUrl(epgParams, epgUrl), {
      successTitle: 'EPG URL Copied!',
      successMessage: 'The EPG URL has been copied to your clipboard.',
    });
  };

  const copyHDHRUrl = async () => {
    await copyToClipboard(buildHDHRUrl(hdhrOutputProfileId, hdhrUrl), {
      successTitle: 'HDHR URL Copied!',
      successMessage: 'The HDHR URL has been copied to your clipboard.',
    });
  };

  const onSortingChange = (column) => {
    const sortField = sorting[0]?.id;
    const sortDirection = sorting[0]?.desc;

    if (sortField == column) {
      if (sortDirection == false) {
        setSorting([
          {
            id: column,
            desc: true,
          },
        ]);
      } else {
        setSorting([]);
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

  const handleDragEnd = async (event) => {
    const { active, over } = event;

    if (isGroupOrder || !over || active.id === over.id) {
      return;
    }

    const activeIndex = rows.findIndex((row) => row.id === active.id);
    const overIndex = rows.findIndex((row) => row.id === over.id);

    if (activeIndex === -1 || overIndex === -1) {
      return;
    }

    const activeChannel = rows[activeIndex].original;
    const overChannel = rows[overIndex].original;

    try {
      // Optimistically update the local state
      const reorderedData = [...data];
      const [movedItem] = reorderedData.splice(activeIndex, 1);
      reorderedData.splice(overIndex, 0, movedItem);
      useChannelsTableStore.setState({ channels: reorderedData });

      // Call backend to reorder
      await reorderChannel(
        activeChannel.id,
        overIndex > activeIndex
          ? overChannel.id
          : rows[overIndex - 1]?.original.id || null
      );

      // Refetch to get updated channel numbers
      await requeryChannels();
    } catch (error) {
      // Revert on error
      console.error('Failed to reorder channel:', error);
      await requeryChannels();
    }
  };
  const moveChannel = (id, direction) => {
    const index = rows.findIndex((row) => row.id === id);
    const neighbor = rows[index + direction];
    if (neighbor) handleDragEnd({ active: { id }, over: { id: neighbor.id } });
  };

  /**
   * useEffect
   */
  useEffect(() => {
    fetchData();
  }, [fetchData]);

  useEffect(() => {
    const prev = prevGroupOrderRef.current;
    prevGroupOrderRef.current = {
      isGroupOrder,
      signature: groupRankSignature,
    };
    if (
      prev.isGroupOrder &&
      isGroupOrder &&
      prev.signature !== groupRankSignature
    ) {
      if (pagination.pageIndex !== 0) {
        setPagination({ ...pagination, pageIndex: 0 });
      } else {
        fetchData({ force: true });
      }
    }
  }, [isGroupOrder, groupRankSignature, fetchData, pagination, setPagination]);

  // Store still has a nullish entry beyond just this render; refetch to clear it.
  useEffect(() => {
    if (!rawChannels.some((c) => !c)) {
      hasAttemptedChannelRepair.current = false;
      return;
    }

    if (!hasAttemptedChannelRepair.current) {
      hasAttemptedChannelRepair.current = true;
      console.warn(
        '[ChannelsTable] Detected nullish entries in channels store; refetching.'
      );
      fetchData();
    }
  }, [rawChannels, fetchData]);

  useEffect(() => {
    const profileName = profiles[selectedProfileId]?.name;
    const profileString =
      selectedProfileId != '0' && profileName ? `/${profileName}` : '';
    setHDHRUrl(`${hdhrUrlBase}${profileString}`);
    setEPGUrl(`${epgUrlBase}${profileString}`);
    setM3UUrl(`${m3uUrlBase}${profileString}`);
  }, [selectedProfileId, profiles]);

  useEffect(() => {
    const startItem = pagination.pageIndex * pagination.pageSize + 1; // +1 to start from 1, not 0
    const endItem = Math.min(
      (pagination.pageIndex + 1) * pagination.pageSize,
      totalCount
    );
    setPaginationString(`${startItem} to ${endItem} of ${totalCount}`);
  }, [pagination.pageIndex, pagination.pageSize, totalCount]);

  // Signal ready when EPG data finishes loading (if channels were already fetched)
  useEffect(() => {
    if (
      hasFetchedData.current &&
      !hasSignaledReady.current &&
      onReady &&
      tvgsLoaded
    ) {
      hasSignaledReady.current = true;
      onReady();
    }
  }, [tvgsLoaded, onReady]);

  const columns = useMemo(
    () => [
      ...(!mobileRows
        ? [{ id: 'expand', size: 24, enableResizing: false }]
        : []),
      {
        id: 'select',
        size: 30,
        enableResizing: false,
      },
      {
        id: 'enabled',
        size: 45,
        enableResizing: false,
        cell: ({ row }) => {
          return (
            <ChannelEnabledSwitch
              rowId={row.original.id}
              selectedProfileId={selectedProfileId}
            />
          );
        },
      },
      {
        id: 'channel_number',
        // Prefer the backend-resolved effective_channel_number so overrides
        // show through to the table. Inline save still writes to the
        // override row via buildInlinePatch in EditableCell.
        accessorFn: (row) => row.effective_channel_number ?? row.channel_number,
        size: columnSizing.channel_number || 40,
        minSize: 0,
        grow: true,
        flexRatio: true,
        enableResizing: pairedColumnSizing.at(-1)?.id !== 'channel_number',
        cell: (props) => <EditableNumberCell {...props} />,
      },
      {
        id: 'name',
        accessorFn: (row) => row.effective_name ?? row.name,
        size: columnSizing.name || 240,
        minSize: 0,
        grow: true,
        flexRatio: true,
        enableResizing: pairedColumnSizing.at(-1)?.id !== 'name',
        cell: (props) => {
          const row = props.row?.original || {};
          const overriddenLabels = listOverriddenFields(row);
          return (
            <Flex align="center" gap={6} style={{ minWidth: 0 }}>
              <Box style={{ minWidth: 0, flex: 1 }}>
                <EditableTextCell {...props} />
              </Box>
              {overriddenLabels.length > 0 && (
                <Tooltip
                  label={`Overrides active: ${overriddenLabels.join(', ')}`}
                >
                  <Box
                    component="span"
                    role="img"
                    aria-label={`Overrides active: ${overriddenLabels.join(', ')}`}
                    style={{ display: 'inline-flex' }}
                  >
                    <Pencil size={14} color="#eab308" aria-hidden="true" />
                  </Box>
                </Tooltip>
              )}
              {row.hidden_from_output && (
                <Tooltip label="Hidden from HDHR, M3U, EPG, and XC output.">
                  <Box
                    component="span"
                    role="img"
                    aria-label="Hidden from HDHR, M3U, EPG, and XC output"
                    style={{ display: 'inline-flex' }}
                  >
                    <EyeOff size={14} color="#9ca3af" aria-hidden="true" />
                  </Box>
                </Tooltip>
              )}
              <CatchupIndicator
                isCatchup={row.is_catchup}
                catchupDays={row.catchup_days}
              />
            </Flex>
          );
        },
      },
      {
        id: 'epg',
        header: 'EPG',
        // Effective EPG id so overridden EPG assignments show in the table.
        accessorFn: (row) => row.effective_epg_data_id ?? row.epg_data_id,
        cell: (props) => (
          <EditableEPGCell
            {...props}
            tvgsById={tvgsById}
            epgs={epgs}
            tvgsLoaded={tvgsLoaded}
          />
        ),
        size: columnSizing.epg || 180,
        minSize: 0,
        grow: true,
        flexRatio: true,
        enableResizing: pairedColumnSizing.at(-1)?.id !== 'epg',
      },
      {
        id: 'channel_group',
        accessorFn: (row) => {
          const effectiveGroupId =
            row.effective_channel_group_id ?? row.channel_group_id;
          return channelGroups[effectiveGroupId]
            ? channelGroups[effectiveGroupId].name
            : '';
        },
        cell: (props) => (
          <EditableGroupCell {...props} channelGroups={channelGroups} />
        ),
        size: columnSizing.channel_group || 180,
        minSize: 0,
        grow: true,
        flexRatio: true,
        enableResizing: false,
      },
      {
        id: 'logo',
        accessorFn: (row) => row.effective_logo_id ?? row.logo_id,
        size: 44,
        minSize: 50,
        maxSize: 120,
        enableResizing: false,
        header: '',
        cell: (props) => (
          <EditableLogoCell
            {...props}
            LazyLogo={LazyLogo}
            ensureLogosLoaded={ensureLogosLoaded}
          />
        ),
      },
      {
        id: 'actions',
        size: compactActions ? 32 : 112,
        enableResizing: false,
        header: '',
        cell: ({ row, table }) => (
          <ChannelRowActions
            key={row.original.id}
            theme={theme}
            row={row}
            table={table}
            editChannel={editChannel}
            deleteChannel={handleDeleteChannel}
            handleWatchStream={handleWatchStream}
            createRecording={createRecording}
            getChannelURL={getChannelURL}
            onOpenStreams={
              onOpenStreams
                ? () => {
                    const current = linkedTableRef.current;
                    if (!current.expandedRowIds.includes(row.original.id))
                      current.onRowExpansion(row);
                    onOpenStreams();
                  }
                : undefined
            }
            narrow={compactActions}
            onMove={
              isUnlocked &&
              !isGroupOrder &&
              authUser.user_level === USER_LEVELS.ADMIN
                ? moveChannel
                : undefined
            }
          />
        ),
      },
    ],
    // Note: columnSizing is intentionally excluded from dependencies to prevent
    // columns from being recreated during drag operations (which causes infinite loops).
    // The column.size values are only used for INITIAL sizing - TanStack Table manages
    // the actual sizes through its own state after initialization.
    // Note: logos is intentionally excluded - LazyLogo components handle their own logo data
    // from the store, so we don't need to recreate columns when logos load.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      selectedProfileId,
      channelGroups,
      theme,
      tvgsById,
      epgs,
      tvgsLoaded,
      editChannel,
      compactActions,
      isUnlocked,
      isGroupOrder,
      data,
      authUser.user_level,
      pairedColumnSizing,
      mobileRows,
      onOpenStreams,
    ]
  );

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
      case 'epg':
        return (
          <MultiSelect
            placeholder="EPG"
            comboboxProps={{ withinPortal: !header.inPopover }}
            variant="unstyled"
            data={epgSelectOptions}
            className="table-input-header"
            size="xs"
            searchable
            clearable
            onClick={stopPropagation}
            onChange={handleEPGChange}
            value={
              Array.isArray(filters.epg)
                ? filters.epg
                : filters.epg
                  ? filters.epg.split(',').filter(Boolean)
                  : []
            }
            style={{ width: '100%' }}
            rightSectionPointerEvents="auto"
            rightSection={React.createElement(sortingIcon, {
              onClick: (e) => {
                e.stopPropagation();
                onSortingChange('epg');
              },
              size: 14,
              style: { cursor: 'pointer' },
            })}
          />
        );
      case 'enabled':
        return (
          <Center style={{ width: '100%' }}>
            <ScanEye size="16" />
          </Center>
        );

      case 'channel_number':
        return (
          <Flex gap={2} align="center">
            #
            <Center
              onClick={(e) => {
                e.stopPropagation();
                onSortingChange('channel_number');
              }}
              style={{ cursor: 'pointer' }}
            >
              {React.createElement(sortingIcon, {
                size: 14,
              })}
            </Center>
          </Flex>
        );

      case 'name':
        return (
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
            style={{ width: '100%' }}
            rightSectionPointerEvents="auto"
            rightSectionWidth={32}
            rightSection={
              <ActionIcon
                className="workspace-sort-control"
                variant="transparent"
                size={28}
                aria-label="Sort channels by name"
                onClick={(e) => {
                  e.stopPropagation();
                  onSortingChange('name');
                }}
              >
                {React.createElement(sortingIcon, { size: 14 })}
              </ActionIcon>
            }
          />
        );

      case 'channel_group':
        return (
          <MultiSelect
            placeholder="Group"
            comboboxProps={{ withinPortal: !header.inPopover }}
            className="table-input-header"
            variant="unstyled"
            data={groupOptions}
            size="xs"
            searchable
            clearable
            onClick={stopPropagation}
            onChange={handleGroupChange}
            value={
              Array.isArray(filters.channel_group)
                ? filters.channel_group
                : filters.channel_group
                  ? filters.channel_group.split(',').filter(Boolean)
                  : []
            }
            style={{ width: '100%' }}
            rightSectionPointerEvents="auto"
            rightSection={React.createElement(sortingIcon, {
              onClick: (e) => {
                e.stopPropagation();
                onSortingChange('channel_group');
              },
              size: 14,
              style: { cursor: 'pointer' },
            })}
          />
        );
    }
  };

  const table = useTable({
    headerPinned,
    setHeaderPinned,
    data,
    columns,
    allRowIds,
    pageCount,
    filters,
    pagination,
    sorting,
    columnSizing,
    setColumnSizing,
    pairedColumnSizing,
    className: `workspace-table ${mobileRows ? 'workspace-mobile-table' : ''}`,
    accessibleLabel: 'Channels',
    activateRowOnClick: true,
    rowReorderControls: mobileRows
      ? (row) => (
          <Stack gap={0}>
            <ActionIcon
              aria-label={`Move ${row.original.name} up`}
              className="reorder-action"
              variant="transparent"
              size={24}
              disabled={row.index < 2}
              onClick={() => moveChannel(row.id, -1)}
            >
              <ArrowUp size={14} />
            </ActionIcon>
            <ActionIcon
              aria-label={`Move ${row.original.name} down`}
              className="reorder-action"
              variant="transparent"
              size={24}
              disabled={row.index === rows.length - 1}
              onClick={() => moveChannel(row.id, 1)}
            >
              <ArrowDown size={14} />
            </ActionIcon>
          </Stack>
        )
      : undefined,
    rowStateKey: rowPresentationKey,
    ignoreCellActivation: isUnlocked,
    onColumnVisibilityChange: setColumnVisibility,
    tableId: 'channels-table',
    onResetColumnSizing: resetColumnSizing,
    fillHeight: true,
    manualPagination: true,
    manualSorting: true,
    manualFiltering: true,
    enableRowSelection: true,
    enableDragDrop: !isGroupOrder && authUser.user_level === USER_LEVELS.ADMIN,
    onRowSelectionChange: onRowSelectionChange,
    onRowExpansionChange: onRowExpansionChange,
    state: {
      pagination,
      sorting,
      columnVisibility: mobileRows
        ? { ...columnVisibility, epg: true, channel_group: true }
        : columnVisibility,
    },
    columnResizeMode: 'onChange',
    expandedRowRenderer: ({ row }) => {
      return (
        <Box
          key={row.id}
          className="tr"
          style={{ display: 'flex', width: '100%' }}
        >
          <ChannelTableStreams channel={row.original} />
        </Box>
      );
    },
    headerCellRenderFns: {
      name: renderHeaderCell,
      channel_number: renderHeaderCell,
      channel_group: renderHeaderCell,
      enabled: renderHeaderCell,
      epg: renderHeaderCell,
    },
    getRowStyles: (row) => {
      const cls = rowClassMap[row.original.id];
      return cls ? { className: cls } : {};
    },
  });

  const rows = table.getRowModel().rows;
  linkedTableRef.current = table;

  return (
    <>
      <Box
        ref={paneRef}
        className="workspace-table-content"
        style={{ '--channel-number-digits': channelNumberDigits }}
      >
        {/* Header Row: outside the Paper */}
        <Flex
          className="workspace-table-title"
          data-mobile={mobileRows || undefined}
          style={{ alignItems: 'center', paddingBottom: 10 }}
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
              color: 'gray.6', // Adjust this to match MUI's theme.palette.text.secondary
              marginBottom: 0,
            }}
          >
            Channels
          </Text>
          <Popover
            opened={outputLink !== null}
            onChange={(opened) => {
              if (!opened) setOutputLink(null);
            }}
            returnFocus
            withArrow
            shadow="md"
            zIndex={1000}
            position="bottom-start"
            withinPortal
          >
            <PopoverTarget>
              <Group className="channel-output-links" gap={5} wrap="nowrap">
                {mobileRows ? (
                  <Menu>
                    <MenuTarget>
                      <Button
                        className="channel-output-links-trigger"
                        size="compact-sm"
                        variant="subtle"
                        color="gray"
                        rightSection={<ChevronDown size={14} />}
                        aria-label="Channel output links"
                      >
                        Links
                      </Button>
                    </MenuTarget>
                    <MenuDropdown>
                      <MenuItem
                        leftSection={<Tv2 size={16} />}
                        onClick={() => setOutputLink('hdhr')}
                      >
                        HDHR
                      </MenuItem>
                      <MenuItem
                        leftSection={<ScreenShare size={16} />}
                        onClick={() => setOutputLink('m3u')}
                      >
                        M3U
                      </MenuItem>
                      <MenuItem
                        leftSection={<Scroll size={16} />}
                        onClick={() => setOutputLink('epg')}
                      >
                        EPG
                      </MenuItem>
                    </MenuDropdown>
                  </Menu>
                ) : (
                  <>
                    <Text size="sm">Links:</Text>
                    <Button
                      onClick={() =>
                        setOutputLink((link) =>
                          link === 'hdhr' ? null : 'hdhr'
                        )
                      }
                      leftSection={<Tv2 size={18} />}
                      size="compact-sm"
                      p={5}
                      color="green"
                      variant="subtle"
                      style={{
                        borderColor: theme.palette.custom.greenMain,
                        color: theme.palette.custom.greenMain,
                      }}
                    >
                      HDHR
                    </Button>
                    <Button
                      leftSection={<ScreenShare size={18} />}
                      size="compact-sm"
                      p={5}
                      variant="subtle"
                      style={{ color: theme.palette.custom.indigoMain }}
                      onClick={() =>
                        setOutputLink((link) => (link === 'm3u' ? null : 'm3u'))
                      }
                    >
                      M3U
                    </Button>
                    <Button
                      leftSection={<Scroll size={18} />}
                      size="compact-sm"
                      p={5}
                      variant="subtle"
                      style={{ color: theme.palette.custom.greyBorder }}
                      onClick={() =>
                        setOutputLink((link) => (link === 'epg' ? null : 'epg'))
                      }
                    >
                      EPG
                    </Button>
                  </>
                )}
              </Group>
            </PopoverTarget>
            <PopoverDropdown>
              {outputLink === 'hdhr' && (
                <Stack
                  gap="sm"
                  style={{
                    width: 'min(400px, calc(100vw - 56px))',
                    maxWidth: 'min(500px, 90vw)',
                  }}
                  onClick={stopPropagation}
                  onMouseDown={stopPropagation}
                >
                  <Text size="sm" c="dimmed">
                    Use this URL in HDHomeRun-compatible apps and IPTV clients.
                  </Text>
                  <TextInput
                    value={buildHDHRUrl(hdhrOutputProfileId, hdhrUrl)}
                    size="sm"
                    readOnly
                    label="Generated URL"
                    style={{ width: '100%' }}
                    rightSection={
                      <ActionIcon
                        onClick={copyHDHRUrl}
                        aria-label="Copy HDHR output URL"
                        size="sm"
                        variant="transparent"
                        color="gray.5"
                      >
                        <Copy size="16" />
                      </ActionIcon>
                    }
                  />
                  <Select
                    label="Output Profile"
                    description="Pre-delivery transcode profile. Overrides the system-wide HDHR default."
                    clearable
                    searchable
                    placeholder="System default"
                    value={hdhrOutputProfileId || null}
                    onChange={(value) => setHdhrOutputProfileId(value || '')}
                    comboboxProps={{ withinPortal: false }}
                    data={outputProfiles
                      .filter((p) => p.is_active)
                      .map((p) => ({ value: `${p.id}`, label: p.name }))}
                  />
                </Stack>
              )}
              {outputLink === 'm3u' && (
                <Stack
                  gap="sm"
                  style={{
                    width: 'min(400px, calc(100vw - 56px))',
                    maxWidth: 'min(500px, 90vw)',
                  }}
                  onClick={stopPropagation}
                  onMouseDown={stopPropagation}
                >
                  <Text size="sm" c="dimmed">
                    Use this URL in your media player or IPTV app to load your
                    channel list.
                  </Text>
                  <TextInput
                    value={buildM3UUrl(m3uParams, m3uUrl)}
                    size="sm"
                    readOnly
                    label="Generated URL"
                    rightSection={
                      <ActionIcon
                        onClick={copyM3UUrl}
                        aria-label="Copy M3U output URL"
                        size="sm"
                        variant="transparent"
                        color="gray.5"
                      >
                        <Copy size="16" />
                      </ActionIcon>
                    }
                  />
                  <Switch
                    label="Use cached logos"
                    description="Proxy channel logos through Dispatcharr"
                    size="sm"
                    checked={m3uParams.cachedlogos}
                    onChange={(event) =>
                      setM3uParams((prev) => ({
                        ...prev,
                        cachedlogos: event.target.checked,
                      }))
                    }
                  />
                  <Switch
                    label="Direct stream URLs"
                    description="Bypass the Dispatcharr proxy; client connects directly to the source"
                    size="sm"
                    checked={m3uParams.direct}
                    onChange={(event) =>
                      setM3uParams((prev) => ({
                        ...prev,
                        direct: event.target.checked,
                      }))
                    }
                  />
                  <Select
                    label="TVG-ID Source"
                    description="Value used as the tvg-id attribute in the M3U"
                    size="sm"
                    value={m3uParams.tvg_id_source}
                    onChange={(value) =>
                      setM3uParams((prev) => ({
                        ...prev,
                        tvg_id_source: value,
                      }))
                    }
                    comboboxProps={{ withinPortal: false }}
                    data={[
                      { value: 'channel_number', label: 'Channel Number' },
                      { value: 'tvg_id', label: 'TVG-ID' },
                      { value: 'gracenote', label: 'Gracenote Station ID' },
                    ]}
                  />
                  <Select
                    label="Output Format"
                    description="Container format for streams embedded in this M3U"
                    clearable
                    placeholder="Server default"
                    value={m3uParams.output_format || null}
                    onChange={(value) =>
                      setM3uParams((prev) => ({
                        ...prev,
                        output_format: value || '',
                      }))
                    }
                    comboboxProps={{ withinPortal: false }}
                    data={OUTPUT_FORMAT_OPTIONS}
                  />
                  <Select
                    label="Output Profile"
                    description="Pre-delivery transcode profile applied to all streams in this M3U"
                    clearable
                    searchable
                    placeholder="No transcoding"
                    value={m3uParams.output_profile || null}
                    onChange={(value) =>
                      setM3uParams((prev) => ({
                        ...prev,
                        output_profile: value || '',
                      }))
                    }
                    comboboxProps={{ withinPortal: false }}
                    data={outputProfiles
                      .filter((p) => p.is_active)
                      .map((p) => ({ value: `${p.id}`, label: p.name }))}
                  />
                </Stack>
              )}
              {outputLink === 'epg' && (
                <Stack
                  gap="sm"
                  style={{
                    width: 'min(400px, calc(100vw - 56px))',
                    maxWidth: 'min(450px, 85vw)',
                  }}
                  onClick={stopPropagation}
                  onMouseDown={stopPropagation}
                >
                  <Text size="sm" c="dimmed">
                    Use this URL in your IPTV app for program guide data.
                    Per-user defaults for days forward/back can be set in
                    account settings, which apply automatically for XC clients.
                  </Text>
                  <TextInput
                    value={buildEPGUrl(epgParams, epgUrl)}
                    size="sm"
                    readOnly
                    label="Generated URL"
                    rightSection={
                      <ActionIcon
                        onClick={copyEPGUrl}
                        aria-label="Copy EPG output URL"
                        size="sm"
                        variant="transparent"
                        color="gray.5"
                      >
                        <Copy size="16" />
                      </ActionIcon>
                    }
                  />
                  <Switch
                    label="Use cached logos"
                    description="Proxy channel logos through Dispatcharr"
                    size="sm"
                    checked={epgParams.cachedlogos}
                    onChange={(event) =>
                      setEpgParams((prev) => ({
                        ...prev,
                        cachedlogos: event.target.checked,
                      }))
                    }
                  />
                  <Select
                    label="TVG-ID Source"
                    description="Value used to match EPG channels to M3U streams"
                    size="sm"
                    value={epgParams.tvg_id_source}
                    onChange={(value) =>
                      setEpgParams((prev) => ({
                        ...prev,
                        tvg_id_source: value,
                      }))
                    }
                    comboboxProps={{ withinPortal: false }}
                    data={[
                      { value: 'channel_number', label: 'Channel Number' },
                      { value: 'tvg_id', label: 'TVG-ID' },
                      { value: 'gracenote', label: 'Gracenote Station ID' },
                    ]}
                  />
                  <NumberInput
                    label="Days forward (0 = all)"
                    description="Limit EPG to this many future days; 0 returns all available data"
                    size="sm"
                    min={0}
                    max={365}
                    value={epgParams.days}
                    onChange={(value) =>
                      setEpgParams((prev) => ({
                        ...prev,
                        days: value || 0,
                      }))
                    }
                  />
                  <NumberInput
                    label="Days back (0 = none)"
                    description="Include this many past days of EPG data (max 30)"
                    size="sm"
                    min={0}
                    max={30}
                    value={epgParams.prev_days}
                    onChange={(value) =>
                      setEpgParams((prev) => ({
                        ...prev,
                        prev_days: value || 0,
                      }))
                    }
                  />
                </Stack>
              )}
            </PopoverDropdown>
          </Popover>
        </Flex>

        {/* Paper container: contains top toolbar and table (or ghost state) */}
        <Paper
          style={{
            display: 'flex',
            flexDirection: 'column',
            height:
              'calc(var(--app-content-height, 100vh) - var(--workspace-navigation-height, 0px) - 60px)',
            backgroundColor: '#27272A',
            position: 'relative',
          }}
        >
          <LoadingOverlay visible={isLoading} />
          {queryError && (
            <Alert
              color="red"
              className="workspace-query-error"
              title="Channels could not be loaded"
            >
              Existing rows and selection are unchanged.
              <Button
                size="xs"
                variant="default"
                onClick={() => fetchData({ force: true })}
              >
                Retry channels
              </Button>
            </Alert>
          )}
          <ChannelTableHeader
            editChannel={editChannel}
            deleteChannels={handleDeleteChannels}
            selectedTableIds={table.selectedTableIds}
            table={table}
            showDisabled={showDisabled}
            setShowDisabled={setShowDisabled}
            showOnlyStreamlessChannels={showOnlyStreamlessChannels}
            setShowOnlyStreamlessChannels={setShowOnlyStreamlessChannels}
            showOnlyStaleChannels={showOnlyStaleChannels}
            setShowOnlyStaleChannels={setShowOnlyStaleChannels}
            showOnlyOverriddenChannels={showOnlyOverriddenChannels}
            setShowOnlyOverriddenChannels={setShowOnlyOverriddenChannels}
            showOnlyCatchupChannels={showOnlyCatchupChannels}
            setShowOnlyCatchupChannels={setShowOnlyCatchupChannels}
            visibilityFilter={visibilityFilter}
            setVisibilityFilter={setVisibilityFilter}
            compact={paneWidth < 600}
            mobileRows={mobileRows}
            columnVisibility={columnVisibility}
            setColumnVisibility={setColumnVisibility}
            renderColumnFilters={() => (
              <Stack gap="xs">
                {!hasChannels && renderHeaderCell({ id: 'name' })}
                {(mobileRows || columnVisibility.epg === false) &&
                  renderHeaderCell({ id: 'epg', inPopover: true })}
                {(mobileRows || columnVisibility.channel_group === false) &&
                  renderHeaderCell({ id: 'channel_group', inPopover: true })}
                <Select
                  label="Sort channels"
                  value={sorting[0]?.id ?? 'channel_number'}
                  comboboxProps={{ withinPortal: false }}
                  onChange={(id) => setSorting([{ id, desc: false }])}
                  data={[
                    { value: 'channel_number', label: 'Number' },
                    { value: 'name', label: 'Name' },
                    { value: 'epg', label: 'EPG' },
                    { value: 'channel_group', label: 'Group' },
                  ]}
                />
                <Switch
                  label="Descending"
                  checked={!!sorting[0]?.desc}
                  onChange={(e) =>
                    setSorting([
                      {
                        id: sorting[0]?.id ?? 'channel_number',
                        desc: e.currentTarget.checked,
                      },
                    ])
                  }
                />
                <Button
                  variant="default"
                  onClick={() => setTableFilters(DEFAULT_CHANNELS_FILTERS)}
                >
                  Clear filters
                </Button>
              </Stack>
            )}
          />

          {/* Table or ghost empty state inside Paper */}
          <Box>
            {channelsTableLength === 0 && !hasChannels && (
              <ChannelsTableOnboarding editChannel={editChannel} />
            )}
          </Box>

          {(channelsTableLength > 0 || hasChannels) && (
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
                {!isLoading && !queryError && data.length === 0 && (
                  <Box role="status" className="workspace-empty">
                    <Text size="sm">
                      No channels match the current filters.
                    </Text>
                    <Button
                      size="xs"
                      variant="default"
                      onClick={() => setTableFilters(DEFAULT_CHANNELS_FILTERS)}
                    >
                      Clear channel filters
                    </Button>
                  </Box>
                )}
                <DndContext
                  sensors={sensors}
                  collisionDetection={closestCenter}
                  onDragEnd={handleDragEnd}
                >
                  <SortableContext
                    items={rows.map((row) => row.id)}
                    strategy={verticalListSortingStrategy}
                  >
                    <CustomTable table={table} />
                  </SortableContext>
                </DndContext>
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
                    aria-label="Channels page size"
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
                    data-selection-count={table.selectedTableIds.length}
                  >
                    {table.selectedTableIds.length > 0
                      ? `${table.selectedTableIds.length} channels selected`
                      : ''}
                  </span>
                </Group>
              </Box>
            </Box>
          )}
        </Paper>

        <ChannelForm
          channel={channel}
          isOpen={channelModalOpen}
          onClose={closeChannelForm}
        />

        <ChannelBatchForm
          channelIds={table.selectedTableIds}
          isOpen={channelBatchModalOpen}
          onClose={closeChannelBatchForm}
        />

        <RecordingForm
          channel={channel}
          isOpen={recordingModalOpen}
          onClose={closeRecordingForm}
        />
      </Box>

      <ConfirmationDialog
        opened={confirmDeleteOpen}
        onClose={() => setConfirmDeleteOpen(false)}
        onConfirm={(stopStream) => {
          const shouldStop = stopStream === true;
          return isBulkDelete
            ? executeDeleteChannels(shouldStop)
            : executeDeleteChannel(deleteTarget, shouldStop);
        }}
        loading={deleting}
        title={`Confirm ${isBulkDelete ? 'Bulk ' : ''}Channel Deletion`}
        message={
          isBulkDelete ? (
            `Are you sure you want to delete ${table.selectedTableIds.length} channels? This action cannot be undone.`
          ) : channelToDelete ? (
            <div style={{ whiteSpace: 'pre-line' }}>
              {`Are you sure you want to delete the following channel?

Name: ${channelToDelete.effective_name ?? channelToDelete.name}
Channel Number: ${channelToDelete.effective_channel_number ?? channelToDelete.channel_number}

This action cannot be undone.`}
            </div>
          ) : (
            'Are you sure you want to delete this channel? This action cannot be undone.'
          )
        }
        confirmLabel="Delete"
        cancelLabel="Cancel"
        actionKey={isBulkDelete ? 'delete-channels' : 'delete-channel'}
        onSuppressChange={suppressWarning}
        showStopStreamOption
        stopStreamLabel="Also stop active channel if playing"
        size="md"
      />
    </>
  );
};

export default ChannelsTable;

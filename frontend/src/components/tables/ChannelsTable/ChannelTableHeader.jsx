import React, { useState } from 'react';
import {
  ActionIcon,
  Box,
  Button,
  Checkbox,
  Flex,
  Group,
  Menu,
  MenuDivider,
  MenuDropdown,
  MenuItem,
  MenuLabel,
  MenuTarget,
  Popover,
  PopoverDropdown,
  PopoverTarget,
  Select,
  Stack,
  Text,
  TextInput,
  Tooltip,
  useMantineTheme,
} from '@mantine/core';
import {
  ArrowDown01,
  Binary,
  CircleCheck,
  EllipsisVertical,
  Eye,
  EyeOff,
  Filter,
  FolderPlus,
  Lock,
  LockOpen,
  Pin,
  PinOff,
  Settings,
  Square,
  SquareCheck,
  SquareMinus,
  SquarePen,
  SquarePlus,
} from 'lucide-react';
import useChannelsStore from '../../../store/channels';
import useChannelsTableStore from '../../../store/channelsTable';
import useAuthStore from '../../../store/auth';
import { USER_LEVELS } from '../../../constants';
import AssignChannelNumbersForm from '../../forms/AssignChannelNumbers';
import GroupManager from '../../forms/GroupManager';
import ConfirmationDialog from '../../ConfirmationDialog';
import useWarningsStore from '../../../store/warnings';
import ProfileModal, { renderProfileOption } from '../../modals/ProfileModal';
import EPGMatchModal from '../../modals/EPGMatchModal';
import AddToProfileModal from '../../modals/AddToProfileModal';
import {
  addChannelProfile,
  deleteChannelProfile,
} from '../../../utils/tables/ChannelsTableUtils.js';

const CreateProfilePopover = React.memo(() => {
  const [opened, setOpened] = useState(false);
  const [name, setName] = useState('');
  const [startEmpty, setStartEmpty] = useState(false);
  const theme = useMantineTheme();

  const authUser = useAuthStore((s) => s.user);

  const setOpen = () => {
    setName('');
    setStartEmpty(false);
    setOpened(!opened);
  };

  const submit = async () => {
    await addChannelProfile({ name, start_empty: startEmpty });
    setName('');
    setStartEmpty(false);
    setOpened(false);
  };

  return (
    <Popover
      opened={opened}
      onChange={setOpen}
      position="bottom"
      withArrow
      shadow="md"
    >
      <PopoverTarget>
        <ActionIcon
          aria-label="Create channel profile"
          variant="transparent"
          color={theme.tailwind.green[5]}
          onClick={setOpen}
          disabled={authUser.user_level != USER_LEVELS.ADMIN}
        >
          <SquarePlus />
        </ActionIcon>
      </PopoverTarget>

      <PopoverDropdown>
        <Stack gap="xs">
          <Group>
            <TextInput
              aria-label="New channel profile name"
              placeholder="Profile Name"
              value={name}
              onChange={(event) => setName(event.currentTarget.value)}
              size="xs"
            />

            <ActionIcon
              aria-label="Save channel profile"
              variant="transparent"
              color={theme.tailwind.green[5]}
              size="sm"
              onClick={submit}
            >
              <CircleCheck />
            </ActionIcon>
          </Group>

          <Checkbox
            label="Start empty"
            description="New profiles include all channels unless checked."
            checked={startEmpty}
            onChange={(event) => setStartEmpty(event.currentTarget.checked)}
            size="xs"
          />
        </Stack>
      </PopoverDropdown>
    </Popover>
  );
});

const ChannelTableHeader = ({
  editChannel,
  deleteChannels,
  selectedTableIds,
  table,
  showDisabled,
  setShowDisabled,
  showOnlyStreamlessChannels,
  setShowOnlyStreamlessChannels,
  showOnlyStaleChannels,
  setShowOnlyStaleChannels,
  showOnlyOverriddenChannels,
  setShowOnlyOverriddenChannels,
  showOnlyCatchupChannels,
  setShowOnlyCatchupChannels,
  visibilityFilter,
  setVisibilityFilter,
  compact = false,
  mobileRows = false,
  columnVisibility = { epg: true, channel_group: true, logo: true },
  setColumnVisibility,
  renderColumnFilters,
}) => {
  const theme = useMantineTheme();

  const [assignNumbersModalOpen, setAssignNumbersModalOpen] = useState(false);
  const [filtersOpened, setFiltersOpened] = useState(false);
  const [groupManagerOpen, setGroupManagerOpen] = useState(false);
  const [epgMatchModalOpen, setEpgMatchModalOpen] = useState(false);
  const [addToProfileModalOpen, setAddToProfileModalOpen] = useState(false);
  const [confirmDeleteProfileOpen, setConfirmDeleteProfileOpen] =
    useState(false);
  const [profileToDelete, setProfileToDelete] = useState(null);
  const [deletingProfile, setDeletingProfile] = useState(false);
  const [profileModalState, setProfileModalState] = useState({
    opened: false,
    mode: null,
    profileId: null,
  });

  const profiles = useChannelsStore((s) => s.profiles);
  const selectedProfileId = useChannelsStore((s) => s.selectedProfileId);
  const setSelectedProfileId = useChannelsStore((s) => s.setSelectedProfileId);
  const authUser = useAuthStore((s) => s.user);
  const isWarningSuppressed = useWarningsStore((s) => s.isWarningSuppressed);
  const suppressWarning = useWarningsStore((s) => s.suppressWarning);
  const isUnlocked = useChannelsTableStore((s) => s.isUnlocked);
  const setIsUnlocked = useChannelsTableStore((s) => s.setIsUnlocked);

  const headerPinned = table?.headerPinned ?? false;
  const setHeaderPinned = table?.setHeaderPinned || (() => {});
  const closeAssignChannelNumbersModal = () => {
    setAssignNumbersModalOpen(false);
  };

  const closeProfileModal = () => {
    setProfileModalState({ opened: false, mode: null, profileId: null });
  };

  const openProfileModal = (mode, profileId) => {
    if (!profiles[profileId]) return;
    setProfileModalState({ opened: true, mode, profileId });
  };

  const deleteProfile = async (id) => {
    // Get profile details for the confirmation dialog
    const profileObj = profiles[id];
    setProfileToDelete(profileObj);

    // Skip warning if it's been suppressed
    if (isWarningSuppressed('delete-profile')) {
      return executeDeleteProfile(id);
    }

    setConfirmDeleteProfileOpen(true);
  };

  const executeDeleteProfile = async (id) => {
    setDeletingProfile(true);
    try {
      await deleteChannelProfile(id);
    } finally {
      setDeletingProfile(false);
      setConfirmDeleteProfileOpen(false);
    }
  };

  const renderModalOption = renderProfileOption(
    theme,
    profiles,
    openProfileModal,
    deleteProfile,
    authUser
  );

  const toggleShowDisabled = () => {
    setShowDisabled(!showDisabled);
  };

  const toggleShowOnlyStreamlessChannels = () => {
    const newVal = !showOnlyStreamlessChannels;
    setShowOnlyStreamlessChannels(newVal);
    if (newVal) {
      // Ensure stale toggle is cleared when enabling streamless-only
      setShowOnlyStaleChannels(false);
    }
  };

  const toggleShowOnlyStaleChannels = () => {
    const newVal = !showOnlyStaleChannels;
    setShowOnlyStaleChannels(newVal);
    if (newVal) {
      // Ensure streamless toggle is cleared when enabling stale-only
      setShowOnlyStreamlessChannels(false);
    }
  };

  const toggleShowOnlyOverriddenChannels = () => {
    if (setShowOnlyOverriddenChannels) {
      setShowOnlyOverriddenChannels(!showOnlyOverriddenChannels);
    }
  };

  const toggleShowOnlyCatchupChannels = () => {
    if (setShowOnlyCatchupChannels) {
      setShowOnlyCatchupChannels(!showOnlyCatchupChannels);
    }
  };

  const toggleHeaderPinned = () => {
    setHeaderPinned(!headerPinned);
  };

  const toggleUnlock = () => {
    setIsUnlocked(!isUnlocked);
  };

  return (
    <Group justify="space-between" wrap="nowrap" className="workspace-toolbar">
      <Group
        gap={5}
        wrap="nowrap"
        style={{ paddingLeft: 6, flex: 1, minWidth: 0 }}
      >
        <Select
          aria-label="Channel profile"
          size="xs"
          allowDeselect={false}
          value={selectedProfileId}
          onChange={setSelectedProfileId}
          data={Object.values(profiles).map((profile) => ({
            label: profile.name,
            value: `${profile.id}`,
          }))}
          renderOption={renderModalOption}
          style={{ minWidth: 70, maxWidth: 190, flex: 1 }}
        />

        <Tooltip label="Create Profile">
          <CreateProfilePopover />
        </Tooltip>

        {isUnlocked && !compact && (
          <Text
            size="xs"
            c="yellow.5"
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 4,
              paddingLeft: 10,
              fontWeight: 500,
            }}
          >
            <LockOpen size={14} />
            Editing Mode
          </Text>
        )}
      </Group>

      <Box
        style={{
          display: 'flex',
          justifyContent: 'flex-end',
          padding: 6,
          flexShrink: 0,
        }}
      >
        <Flex gap={6}>
          <Menu
            shadow="md"
            width={280}
            opened={filtersOpened}
            onChange={setFiltersOpened}
            closeOnItemClick={false}
          >
            <MenuTarget>
              <Button
                aria-label="Channel filters"
                size="xs"
                variant="default"
                p={5}
              >
                <Filter size={18} />
              </Button>
            </MenuTarget>

            <MenuDropdown>
              {filtersOpened && renderColumnFilters && (
                <Box p="xs">{renderColumnFilters()}</Box>
              )}
              <MenuItem
                onClick={toggleShowDisabled}
                leftSection={
                  showDisabled ? <Eye size={18} /> : <EyeOff size={18} />
                }
                disabled={selectedProfileId === '0'}
              >
                <Text size="xs">
                  {showDisabled ? 'Hide Disabled' : 'Show Disabled'}
                </Text>
              </MenuItem>

              <MenuItem
                onClick={toggleShowOnlyStreamlessChannels}
                leftSection={
                  showOnlyStreamlessChannels ? (
                    <SquareCheck size={18} />
                  ) : (
                    <Square size={18} />
                  )
                }
              >
                <Text size="xs">Only Empty Channels</Text>
              </MenuItem>

              <MenuItem
                onClick={toggleShowOnlyStaleChannels}
                leftSection={
                  showOnlyStaleChannels ? (
                    <SquareCheck size={18} />
                  ) : (
                    <Square size={18} />
                  )
                }
              >
                <Text size="xs">Has Stale Streams</Text>
              </MenuItem>

              <MenuItem
                onClick={toggleShowOnlyOverriddenChannels}
                leftSection={
                  showOnlyOverriddenChannels ? (
                    <SquareCheck size={18} />
                  ) : (
                    <Square size={18} />
                  )
                }
              >
                <Text size="xs">Has Overrides</Text>
              </MenuItem>

              <MenuItem
                onClick={toggleShowOnlyCatchupChannels}
                leftSection={
                  showOnlyCatchupChannels ? (
                    <SquareCheck size={18} />
                  ) : (
                    <Square size={18} />
                  )
                }
              >
                <Text size="xs">Only Catch-up</Text>
              </MenuItem>

              <MenuDivider />
              <MenuLabel>
                <Text size="xs">Visibility</Text>
              </MenuLabel>

              {[
                { value: 'active', label: 'Active Only' },
                { value: 'hidden', label: 'Hidden Only' },
                { value: 'all', label: 'Show All' },
              ].map(({ value, label }) => (
                <MenuItem
                  key={value}
                  onClick={() =>
                    setVisibilityFilter && setVisibilityFilter(value)
                  }
                  leftSection={
                    visibilityFilter === value ? (
                      <SquareCheck size={18} />
                    ) : (
                      <Square size={18} />
                    )
                  }
                >
                  <Text size="xs">{label}</Text>
                </MenuItem>
              ))}
            </MenuDropdown>
          </Menu>

          {!compact && (
            <Tooltip label="Edit" openDelay={500}>
              <Button
                aria-label="Edit selected channels"
                variant="default"
                size="xs"
                onClick={() => editChannel()}
                disabled={
                  selectedTableIds.length == 0 ||
                  authUser.user_level != USER_LEVELS.ADMIN
                }
                p={5}
              >
                <SquarePen size={18} />
              </Button>
            </Tooltip>
          )}

          {!compact && (
            <Tooltip label="Delete" openDelay={500}>
              <Button
                aria-label="Delete selected channels"
                variant="default"
                size="xs"
                onClick={deleteChannels}
                disabled={
                  selectedTableIds.length == 0 ||
                  authUser.user_level != USER_LEVELS.ADMIN
                }
                p={5}
              >
                <SquareMinus size={18} />
              </Button>
            </Tooltip>
          )}

          {!compact && (
            <Tooltip label="Add to Profile" openDelay={500}>
              <Button
                aria-label="Add selected channels to profile"
                variant="default"
                size="xs"
                onClick={() => setAddToProfileModalOpen(true)}
                disabled={
                  selectedTableIds.length == 0 ||
                  authUser.user_level != USER_LEVELS.ADMIN
                }
                p={5}
              >
                <FolderPlus size={18} />
              </Button>
            </Tooltip>
          )}

          <Tooltip label="Add Channel" openDelay={500}>
            <Button
              aria-label="Add Channel"
              variant="light"
              size="xs"
              onClick={() => editChannel(null, { forceAdd: true })}
              disabled={authUser.user_level != USER_LEVELS.ADMIN}
              p={5}
              color={theme.tailwind.green[5]}
              style={{
                ...(authUser.user_level == USER_LEVELS.ADMIN && {
                  borderWidth: '1px',
                  borderColor: theme.tailwind.green[5],
                  color: 'white',
                }),
              }}
            >
              <SquarePlus size={18} />
            </Button>
          </Tooltip>

          <Menu>
            <MenuTarget>
              <ActionIcon
                aria-label="Channel table settings"
                variant="default"
                size={30}
              >
                <EllipsisVertical size={18} />
              </ActionIcon>
            </MenuTarget>

            <MenuDropdown>
              {compact && (
                <>
                  <MenuItem
                    onClick={() => editChannel()}
                    disabled={
                      !selectedTableIds.length ||
                      authUser.user_level !== USER_LEVELS.ADMIN
                    }
                  >
                    Edit selected channels
                  </MenuItem>
                  <MenuItem
                    onClick={deleteChannels}
                    disabled={
                      !selectedTableIds.length ||
                      authUser.user_level !== USER_LEVELS.ADMIN
                    }
                  >
                    Delete selected channels
                  </MenuItem>
                  <MenuItem
                    onClick={() => setAddToProfileModalOpen(true)}
                    disabled={
                      !selectedTableIds.length ||
                      authUser.user_level !== USER_LEVELS.ADMIN
                    }
                  >
                    Add selected channels to profile
                  </MenuItem>
                </>
              )}
              {setColumnVisibility && (
                <>
                  <MenuLabel>Columns</MenuLabel>
                  {[
                    ['epg', 'EPG'],
                    ['channel_group', 'Group'],
                    ['logo', 'Logo'],
                  ]
                    .filter(([id]) => !mobileRows || id === 'logo')
                    .map(([id, label]) => (
                      <MenuItem
                        key={id}
                        onClick={() =>
                          setColumnVisibility((previous) => ({
                            ...previous,
                            [id]: previous[id] === false,
                          }))
                        }
                        leftSection={
                          columnVisibility[id] === false ? (
                            <EyeOff size={16} />
                          ) : (
                            <Eye size={16} />
                          )
                        }
                      >
                        {label}
                      </MenuItem>
                    ))}
                  {!mobileRows && (
                    <MenuItem
                      onClick={() =>
                        setColumnVisibility({
                          epg: true,
                          channel_group: true,
                          logo: true,
                        })
                      }
                    >
                      Restore all columns
                    </MenuItem>
                  )}
                  <MenuDivider />
                </>
              )}
              <MenuLabel>Row density</MenuLabel>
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
              <MenuDivider />
              <MenuItem
                leftSection={
                  headerPinned ? <Pin size={18} /> : <PinOff size={18} />
                }
                onClick={toggleHeaderPinned}
              >
                <Text size="xs">
                  {headerPinned ? 'Unpin Headers' : 'Pin Headers'}
                </Text>
              </MenuItem>

              <MenuItem
                leftSection={
                  isUnlocked ? <LockOpen size={18} /> : <Lock size={18} />
                }
                onClick={toggleUnlock}
                disabled={authUser.user_level != USER_LEVELS.ADMIN}
              >
                <Text size="xs">
                  {mobileRows
                    ? isUnlocked
                      ? 'Disable reordering'
                      : 'Enable reordering'
                    : isUnlocked
                      ? 'Lock Table'
                      : 'Unlock for Editing'}
                </Text>
              </MenuItem>

              <MenuDivider />

              <MenuItem
                leftSection={<ArrowDown01 size={18} />}
                disabled={
                  selectedTableIds.length == 0 ||
                  authUser.user_level != USER_LEVELS.ADMIN
                }
                onClick={() => setAssignNumbersModalOpen(true)}
              >
                <Text size="xs">Assign #s</Text>
              </MenuItem>

              <MenuItem
                leftSection={<Binary size={18} />}
                disabled={authUser.user_level != USER_LEVELS.ADMIN}
                onClick={() => setEpgMatchModalOpen(true)}
              >
                <Text size="xs">
                  {selectedTableIds.length > 0
                    ? `Auto-Match (${selectedTableIds.length} selected)`
                    : 'Auto-Match EPG'}
                </Text>
              </MenuItem>

              <MenuItem
                leftSection={<Settings size={18} />}
                disabled={authUser.user_level != USER_LEVELS.ADMIN}
                onClick={() => setGroupManagerOpen(true)}
              >
                <Text size="xs">Edit Groups</Text>
              </MenuItem>
            </MenuDropdown>
          </Menu>
        </Flex>
      </Box>

      <ProfileModal
        opened={profileModalState.opened}
        onClose={closeProfileModal}
        mode={profileModalState.mode}
        profile={
          profileModalState.profileId
            ? profiles[profileModalState.profileId]
            : null
        }
        onDeleteProfile={deleteProfile}
      />

      <AssignChannelNumbersForm
        channelIds={selectedTableIds}
        isOpen={assignNumbersModalOpen}
        onClose={closeAssignChannelNumbersModal}
      />

      <GroupManager
        isOpen={groupManagerOpen}
        onClose={() => setGroupManagerOpen(false)}
      />

      <EPGMatchModal
        opened={epgMatchModalOpen}
        onClose={() => setEpgMatchModalOpen(false)}
        selectedChannelIds={selectedTableIds}
      />

      <AddToProfileModal
        opened={addToProfileModalOpen}
        onClose={() => setAddToProfileModalOpen(false)}
        channelIds={selectedTableIds}
        profiles={profiles}
        excludeProfileId={selectedProfileId}
      />

      <ConfirmationDialog
        opened={confirmDeleteProfileOpen}
        onClose={() => setConfirmDeleteProfileOpen(false)}
        onConfirm={() => executeDeleteProfile(profileToDelete?.id)}
        loading={deletingProfile}
        title="Confirm Profile Deletion"
        message={
          profileToDelete ? (
            <div style={{ whiteSpace: 'pre-line' }}>
              {`Are you sure you want to delete the following profile?

Name: ${profileToDelete.name}

This action cannot be undone.`}
            </div>
          ) : (
            'Are you sure you want to delete this profile? This action cannot be undone.'
          )
        }
        confirmLabel="Delete"
        cancelLabel="Cancel"
        actionKey="delete-profile"
        onSuppressChange={suppressWarning}
        size="md"
      />
    </Group>
  );
};

export default ChannelTableHeader;

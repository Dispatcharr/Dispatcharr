import { create } from 'zustand';
import api from '../api';
import { showNotification } from '../utils/notificationUtils.js';
import useUsersStore from './users';
import { readStoredJSON, writeStoredJSON } from '../hooks/useBrowserStorage';
import { hasGuideIndicator } from '../utils/guideRecordingFilter.js';

const defaultProfiles = { 0: { id: '0', name: 'All', channels: new Set() } };
const SELECTED_PROFILE_ID_KEY = 'channels-selected-profile-id';
const DEFAULT_SELECTED_PROFILE_ID = '0';

const persistSelectedProfileId = (id) => {
  writeStoredJSON(SELECTED_PROFILE_ID_KEY, id, 'session');
};

// Seconds-precision timestamp recorded when this module is first loaded.
// Compared against client.connected_at (also in seconds) to distinguish connections
// that were already active before the page loaded from ones that started after.
const pageLoadTime = Date.now() / 1000;

// Recording requests overlap (Guide, DVR page, websocket events) and can finish
// out of order. A response is dropped once a newer full list has been applied.
// The Guide's partial list never counts as newer, so it cannot cause a full
// list that is still on its way to be dropped.
let recordingsRequest = 0;
let appliedFullRecordingsRequest = 0;
let appliedGuideRecordingsRequest = 0;

// The Guide list holds only recordings that get an indicator, so it replaces
// those and keeps the rest of an already loaded list for the DVR page.
const mergeGuideRecordings = (current, guideRecordings) => {
  const ids = new Set(guideRecordings.map((r) => r.id));
  const kept = current.filter((r) => !ids.has(r.id) && !hasGuideIndicator(r));
  // Keep the same array when there is nothing to add or remove, so the guide
  // does not re-render.
  if (!guideRecordings.length && kept.length === current.length) return current;
  return [...kept, ...guideRecordings];
};

// Returns true when a client connected after the page was loaded (genuinely new).
// Falls back to true when connected_at is absent so we don't silently drop notifications.
const isClientNewSincePageLoad = (client) =>
  !client.connected_at || client.connected_at >= pageLoadTime;

// Resolve identity info for a client: { username, ip }.
// username is null when no user account is linked.
const getClientIdentity = (client) => {
  let username = null;
  if (client?.user_id && client.user_id !== '0') {
    const users = useUsersStore.getState().users;
    const user = users.find((u) => String(u.id) === String(client.user_id));
    if (user?.username) username = user.username;
  }
  return { username, ip: client?.ip_address || 'unknown' };
};

// Build a two-line notification message: channel name on top, identity below.
const clientMessage = (channelName, client) => {
  const { username, ip } = getClientIdentity(client);
  const identity = username ? `${username} (${ip})` : ip;
  return (
    <>
      <div>{channelName}</div>
      <div style={{ marginTop: 2 }}>{identity}</div>
    </>
  );
};

const reduceChannels = (channels) => {
  const channelsByUUID = {};
  const channelsByID = channels.reduce((acc, channel) => {
    acc[channel.id] = channel;
    channelsByUUID[channel.uuid] = channel.id;
    return acc;
  }, {});
  return { channelsByUUID, channelsByID };
};

const showNotificationIfChannelStopped = (
  oldChannels,
  newChannels,
  channelsByUUID,
  channels
) => {
  // Safe on first poll: oldChannels is {} so the loop body never runs and no false "stopped" notifications fire.
  for (const uuid in oldChannels) {
    if (newChannels[uuid] === undefined) {
      const channelId = channelsByUUID[uuid];
      const channel = channelId && channels[channelId];
      const channelName =
        channel?.name || oldChannels[uuid]?.channel_name || `Channel (${uuid})`;
      showNotification({
        title: 'Channel streaming stopped',
        message: channelName,
        color: 'blue.5',
      });
    }
  }
};

const showNotificationIfClientStopped = (
  oldClients,
  newClients,
  channelsByUUID,
  channels
) => {
  // Safe on first poll: oldClients is {} so the loop body never runs and no false "stopped" notifications fire.
  for (const clientId in oldClients) {
    if (newClients[clientId] === undefined) {
      const client = oldClients[clientId];
      const channelId = client?.channel_id
        ? channelsByUUID[client.channel_id]
        : undefined;
      const channel = channelId && channels[channelId];
      const channelName =
        channel?.name ||
        client?.channel_name ||
        (client?.channel_id ? `Channel (${client.channel_id})` : null);
      const { username, ip } = getClientIdentity(client);
      const identity = username ? `${username} (${ip})` : ip;
      showNotification({
        title: 'Client stopped streaming',
        message: channelName ? (
          <>
            <div>{channelName}</div>
            <div style={{ marginTop: 2 }}>{identity}</div>
          </>
        ) : (
          identity
        ),
        color: 'blue.5',
      });
    }
  }
};

const useChannelsStore = create((set, get) => ({
  channels: [],
  channelIds: [],
  channelsByUUID: {},
  channelGroups: {},
  profiles: {},
  selectedProfileId: readStoredJSON(
    SELECTED_PROFILE_ID_KEY,
    DEFAULT_SELECTED_PROFILE_ID,
    'session'
  ),
  channelsPageSelection: [],
  stats: {},
  activeChannels: {},
  activeClients: {},
  activeVodConnections: [],
  activeTimeshiftSessions: [],
  recordings: [],
  recurringRules: [],
  isLoading: false,
  error: null,
  forceUpdate: 0,

  triggerUpdate: () => {
    set({ forceUpdate: new Date() });
  },

  fetchChannelIds: async () => {
    set({ isLoading: true, error: null });
    try {
      const channelIds = await api.getAllChannelIds();
      set({
        channelIds,
        isLoading: false,
      });
    } catch (error) {
      set({ error: error.message, isLoading: false });
    }
  },

  fetchChannels: async () => {
    set({ isLoading: true, error: null });
    try {
      const channels = await api.getChannels();
      const { channelsByUUID, channelsByID } = reduceChannels(channels);
      set({
        channels: channelsByID,
        channelsByUUID,
        isLoading: false,
      });
    } catch (error) {
      set({ error: error.message, isLoading: false });
    }
  },

  fetchChannelGroups: async () => {
    try {
      const channelGroups = await api.getChannelGroups();

      // Process groups to add association flags
      const processedGroups = channelGroups.reduce((acc, group) => {
        acc[group.id] = {
          ...group,
          hasChannels: group.channel_count > 0,
          hasM3UAccounts: group.m3u_account_count > 0,
          canEdit: group.m3u_account_count === 0 || group.is_custom,
          canDelete:
            group.channel_count === 0 &&
            group.m3u_account_count === 0,
        };
        return acc;
      }, {});

      set((state) => ({
        channelGroups: processedGroups,
      }));
    } catch (error) {
      console.error('Failed to fetch channel groups:', error);
      set({ error: 'Failed to load channel groups.', isLoading: false });
    }
  },

  fetchChannelProfiles: async () => {
    set({ isLoading: true, error: null });
    try {
      const profiles = await api.getChannelProfiles();
      const nextProfiles = profiles.reduce(
        (acc, profile) => {
          acc[profile.id] = {
            ...profile,
            channels: new Set(profile.channels),
          };
          return acc;
        },
        {
          0: {
            ...defaultProfiles[0],
            channels: new Set(),
          },
        }
      );

      set((state) => {
        const selectedStillExists =
          state.selectedProfileId === DEFAULT_SELECTED_PROFILE_ID ||
          nextProfiles[state.selectedProfileId] !== undefined;
        const nextSelectedProfileId = selectedStillExists
          ? state.selectedProfileId
          : DEFAULT_SELECTED_PROFILE_ID;

        if (nextSelectedProfileId !== state.selectedProfileId) {
          persistSelectedProfileId(nextSelectedProfileId);
        }

        return {
          profiles: nextProfiles,
          selectedProfileId: nextSelectedProfileId,
          isLoading: false,
        };
      });
    } catch (error) {
      console.error('Failed to fetch channel profiles:', error);
      set({ error: 'Failed to load channel profiles.', isLoading: false });
    }
  },

  addChannel: (newChannel) => {
    get().fetchChannelProfiles();
    set((state) => {
      const profiles = { ...state.profiles };
      Object.values(profiles).forEach((item) => {
        item.channels.add(newChannel.id);
      });

      return {
        channels: {
          ...state.channels,
          [newChannel.id]: newChannel,
        },
        channelsByUUID: {
          ...state.channelsByUUID,
          [newChannel.uuid]: newChannel.id,
        },
        profiles,
      };
    });
  },

  addChannels: (newChannels) =>
    set((state) => {
      const { channelsByUUID, channelsByID } = reduceChannels(newChannels);

      // Don't automatically add to all profiles anymore - let the backend handle profile assignments
      // Just maintain the existing profile structure
      return {
        channels: {
          ...state.channels,
          ...channelsByID,
        },
        channelsByUUID: {
          ...state.channelsByUUID,
          ...channelsByUUID,
        },
      };
    }),

  updateChannel: (channel) =>
    set((state) => ({
      channels: {
        ...state.channels,
        [channel.id]: channel,
      },
      channelsByUUID: {
        ...state.channelsByUUID,
        [channel.uuid]: channel.id,
      },
    })),

  updateChannels: (channels) => {
    // Ensure channels is an array
    if (!Array.isArray(channels)) {
      console.error(
        'updateChannels expects an array, received:',
        typeof channels,
        channels
      );
      return;
    }

    const { channelsByUUID, updatedChannels } = reduceChannels(channels);

    set((state) => ({
      channels: {
        ...state.channels,
        ...updatedChannels,
      },
      channelsByUUID: {
        ...state.channelsByUUID,
        ...channelsByUUID,
      },
    }));
  },

  removeChannels: (channelIds) => {
    set((state) => {
      const updatedChannels = { ...state.channels };
      const channelsByUUID = { ...state.channelsByUUID };
      const channelIdsSet = new Set(state.channelIds); // Convert to Set for O(1) lookups
      for (const id of channelIds) {
        delete updatedChannels[id];
        channelIdsSet.delete(id);

        for (const uuid in channelsByUUID) {
          if (channelsByUUID[uuid] == id) {
            delete channelsByUUID[uuid];
            break;
          }
        }
      }

      console.log(channelIdsSet);
      return {
        channels: updatedChannels,
        channelsByUUID,
        channelIds: Array.from(channelIdsSet),
      };
    });
  },

  addChannelGroup: (newChannelGroup) =>
    set((state) => ({
      channelGroups: {
        ...state.channelGroups,
        [newChannelGroup.id]: newChannelGroup,
      },
    })),

  updateChannelGroup: (channelGroup) =>
    set((state) => ({
      channelGroups: {
        ...state.channelGroups,
        [channelGroup.id]: channelGroup,
      },
    })),

  removeChannelGroup: (groupId) =>
    set((state) => {
      const { [groupId]: removed, ...remainingGroups } = state.channelGroups;
      return { channelGroups: remainingGroups };
    }),

  addProfile: (profile) => {
    const nextSelectedProfileId = String(profile.id);
    persistSelectedProfileId(nextSelectedProfileId);
    set((state) => ({
      profiles: {
        ...state.profiles,
        [profile.id]: {
          ...profile,
          channels: new Set(profile.channels),
        },
      },
      selectedProfileId: nextSelectedProfileId,
    }));
  },

  updateProfile: (profile) =>
    set((state) => ({
      profiles: {
        ...state.profiles,
        [profile.id]: {
          ...profile,
          channels: new Set(profile.channels),
        },
      },
    })),

  removeProfiles: (profileIds) =>
    set((state) => {
      const updatedProfiles = { ...state.profiles };
      const removedIds = new Set(profileIds.map(String));
      for (const id of profileIds) {
        delete updatedProfiles[id];
      }

      // Compare as strings: Select values are strings, but profile.id from the
      // API (and confirmation dialog) is a number.
      const nextSelectedProfileId = removedIds.has(
        String(state.selectedProfileId)
      )
        ? DEFAULT_SELECTED_PROFILE_ID
        : state.selectedProfileId;

      if (nextSelectedProfileId !== state.selectedProfileId) {
        persistSelectedProfileId(nextSelectedProfileId);
      }

      return {
        profiles: updatedProfiles,
        selectedProfileId: nextSelectedProfileId,
      };
    }),

  updateProfileChannels: (channelIds, profileId, enabled) =>
    set((state) => {
      const profile = state.profiles[profileId];
      if (!profile) return {};

      const currentChannelsSet = profile.channels;
      let hasChanged = false;

      if (enabled) {
        for (const id of channelIds) {
          if (!currentChannelsSet.has(id)) {
            currentChannelsSet.add(id);
            hasChanged = true;
          }
        }
      } else {
        for (const id of channelIds) {
          if (currentChannelsSet.has(id)) {
            currentChannelsSet.delete(id);
            hasChanged = true;
          }
        }
      }

      if (!hasChanged) return {}; // No need to update anything

      const updatedProfile = {
        ...profile,
        channels: currentChannelsSet,
      };

      return {
        profiles: {
          ...state.profiles,
          [profileId]: updatedProfile,
        },
      };
    }),

  setChannelsPageSelection: (channelsPageSelection) =>
    set(() => ({ channelsPageSelection })),

  setSelectedProfileId: (id) => {
    const nextId =
      id === null || id === undefined || id === ''
        ? DEFAULT_SELECTED_PROFILE_ID
        : String(id);
    persistSelectedProfileId(nextId);
    set(() => ({
      selectedProfileId: nextId,
    }));
  },

  setChannelStats: (stats) => {
    return set((state) => {
      const {
        channels,
        activeChannels: oldChannels,
        activeClients: oldClients,
        channelsByUUID,
      } = state;
      const newClients = {};

      const newChannels = stats.channels.reduce((acc, ch) => {
        acc[ch.channel_id] = ch;
        return acc;
      }, {});

      stats.channels.forEach((ch) => {
        const channelId = channelsByUUID[ch.channel_id];
        const channel = channelId ? channels[channelId] : null;
        const channelName =
          channel?.name || ch.channel_name || `Channel (${ch.channel_id})`;
        const isNewChannel = oldChannels[ch.channel_id] === undefined;

        ch.clients.forEach((client) => {
          newClients[client.client_id] = client;
        });

        if (isNewChannel) {
          // Only notify for clients that connected after the page loaded.
          // This naturally suppresses pre-existing connections on the first poll
          // while still firing for connections that started mid-session.
          const genuinelyNewClients = ch.clients.filter(
            (client) =>
              oldClients[client.client_id] === undefined &&
              isClientNewSincePageLoad(client)
          );
          if (genuinelyNewClients.length > 0) {
            showNotification({
              title: 'Channel started streaming',
              message: clientMessage(channelName, genuinelyNewClients[0]),
              color: 'blue.5',
            });
            genuinelyNewClients.slice(1).forEach((client) => {
              showNotification({
                title: 'New client started streaming',
                message: clientMessage(channelName, client),
                color: 'blue.5',
              });
            });
          }
        } else {
          // Existing channel, notify only for clients that just joined.
          ch.clients.forEach((client) => {
            if (
              oldClients[client.client_id] === undefined &&
              isClientNewSincePageLoad(client)
            ) {
              showNotification({
                title: 'New client started streaming',
                message: clientMessage(channelName, client),
                color: 'blue.5',
              });
            }
          });
        }
      });

      showNotificationIfChannelStopped(
        oldChannels,
        newChannels,
        channelsByUUID,
        channels
      );
      showNotificationIfClientStopped(
        oldClients,
        newClients,
        channelsByUUID,
        channels
      );

      return {
        stats,
        activeChannels: newChannels,
        activeClients: newClients,
      };
    });
  },

  setVodStats: (stats) => {
    set({ activeVodConnections: stats.vod_connections || [] });
  },

  setTimeshiftStats: (stats) => {
    return set((state) => {
      const sessions = stats.timeshift_sessions || [];
      const oldSessions = state.activeTimeshiftSessions.reduce(
        (acc, session) => {
          acc[session.session_id] = session;
          return acc;
        },
        {}
      );
      const newSessions = sessions.reduce((acc, session) => {
        acc[session.session_id] = session;
        return acc;
      }, {});

      sessions.forEach((session) => {
        const isNewSession = oldSessions[session.session_id] === undefined;
        const primaryClient = session.connections?.[0];
        if (!primaryClient) {
          return;
        }

        if (isNewSession && isClientNewSincePageLoad(primaryClient)) {
          showNotification({
            title: 'Catch-up started',
            message: clientMessage(session.channel_name, primaryClient),
            color: 'blue.5',
          });
          return;
        }

        const oldConnIds = new Set(
          (oldSessions[session.session_id]?.connections || []).map(
            (client) => client.client_id
          )
        );
        session.connections.forEach((client) => {
          if (
            !oldConnIds.has(client.client_id) &&
            isClientNewSincePageLoad(client)
          ) {
            showNotification({
              title: 'Catch-up started',
              message: clientMessage(session.channel_name, client),
              color: 'blue.5',
            });
          }
        });
      });

      for (const sessionId in oldSessions) {
        if (newSessions[sessionId] === undefined) {
          const session = oldSessions[sessionId];
          const client = session.connections?.[0];
          showNotification({
            title: 'Catch-up ended',
            message: client
              ? clientMessage(session.channel_name, client)
              : session.channel_name,
            color: 'blue.5',
          });
        }
      }

      return { activeTimeshiftSessions: sessions };
    });
  },

  fetchRecordings: async () => {
    const request = ++recordingsRequest;
    try {
      const recordings = await api.getRecordings();
      if (request < appliedFullRecordingsRequest) return;
      appliedFullRecordingsRequest = request;
      set({ recordings });
    } catch (error) {
      console.error('Failed to fetch recordings:', error);
    }
  },

  fetchGuideRecordings: async () => {
    const request = ++recordingsRequest;
    try {
      const guideRecordings = await api.getRecordings({ forGuide: true });
      if (
        request < appliedFullRecordingsRequest ||
        request < appliedGuideRecordingsRequest
      ) {
        return;
      }
      appliedGuideRecordingsRequest = request;
      set((state) => {
        const recordings = mergeGuideRecordings(
          state.recordings,
          guideRecordings
        );
        return recordings === state.recordings ? state : { recordings };
      });
    } catch (error) {
      console.error('Failed to fetch guide recordings:', error);
    }
  },

  fetchRecurringRules: async () => {
    try {
      const rules = await api.listRecurringRules();
      set({ recurringRules: Array.isArray(rules) ? rules : [] });
    } catch (error) {
      console.error('Failed to fetch recurring DVR rules:', error);
      set({ error: 'Failed to load recurring DVR rules.' });
    }
  },

  removeRecurringRule: (id) =>
    set((state) => ({
      recurringRules: Array.isArray(state.recurringRules)
        ? state.recurringRules.filter((rule) => String(rule?.id) !== String(id))
        : [],
    })),

  // Optimistically remove a single recording from the local store
  removeRecording: (id) =>
    set((state) => {
      const target = String(id);
      const current = state.recordings;
      if (Array.isArray(current)) {
        // Early return if item doesn't exist — avoids a new array reference
        // (and thus a needless re-render) when called redundantly, e.g. both
        // the optimistic API delete and the WS recording_cancelled handler.
        if (!current.some((r) => String(r?.id) === target)) return {};
        return {
          recordings: current.filter((r) => String(r?.id) !== target),
        };
      }
      if (current && typeof current === 'object') {
        if (!Object.values(current).some((r) => String(r?.id) === target))
          return {};
        const next = { ...current };
        for (const k of Object.keys(next)) {
          try {
            if (String(next[k]?.id) === target) delete next[k];
          } catch {}
        }
        return { recordings: next };
      }
      return {};
    }),

  // Add helper methods for validation
  canEditChannelGroup: (groupIdOrGroup) => {
    const groupId =
      typeof groupIdOrGroup === 'object' ? groupIdOrGroup.id : groupIdOrGroup;
    return get().channelGroups[groupId]?.canEdit ?? true;
  },

  canDeleteChannelGroup: (groupIdOrGroup) => {
    const groupId =
      typeof groupIdOrGroup === 'object' ? groupIdOrGroup.id : groupIdOrGroup;
    return get().channelGroups[groupId]?.canDelete ?? true;
  },
}));

export default useChannelsStore;

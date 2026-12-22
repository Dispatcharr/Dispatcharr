import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, beforeEach, vi } from 'vitest';
import useChannelsStore from '../channels';
import api from '../../api';
import { showNotification } from '../../utils/notificationUtils';

// Mock dependencies
vi.mock('../../api');
vi.mock('../../utils/notificationUtils');

const createStorageMock = () => {
  let store = {};
  return {
    getItem: vi.fn((key) => (key in store ? store[key] : null)),
    setItem: vi.fn((key, value) => {
      store[key] = value.toString();
    }),
    clear: vi.fn(() => {
      store = {};
    }),
    removeItem: vi.fn((key) => {
      delete store[key];
    }),
  };
};

describe('useChannelsStore', () => {
  beforeEach(() => {
    globalThis.localStorage = createStorageMock();
    globalThis.sessionStorage = createStorageMock();
    vi.clearAllMocks();
    // Reset store state between tests
    useChannelsStore.setState({
      channels: {},
      channelsByUUID: {},
      channelGroups: {},
      profiles: { 0: { id: '0', name: 'All', channels: new Set() } },
      selectedProfileId: '0',
      channelsPageSelection: [],
      stats: {},
      activeChannels: {},
      activeClients: {},
      activeTimeshiftSessions: [],
      recordings: [],
      recurringRules: [],
      isLoading: false,
      error: null,
      forceUpdate: 0,
    });
  });

  describe('fetchChannelIds', () => {
    it('should fetch and store channels successfully', async () => {
      const mockChannelIds = [1, 2];
      api.getAllChannelIds.mockResolvedValue(mockChannelIds);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        await result.current.fetchChannelIds();
      });

      expect(api.getAllChannelIds).toHaveBeenCalledOnce();
      expect(result.current.channelIds).toEqual(mockChannelIds);
      expect(result.current.isLoading).toBe(false);
      expect(result.current.error).toBeNull();
    });

    it('should handle fetch error', async () => {
      const errorMessage = 'Network error';
      api.getAllChannelIds.mockRejectedValue(new Error(errorMessage));

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        await result.current.fetchChannelIds();
      });

      expect(result.current.error).toBe(errorMessage);
      expect(result.current.isLoading).toBe(false);
    });
  });

  describe('fetchChannelGroups', () => {
    it('should fetch and process channel groups', async () => {
      const mockGroups = [
        {
          id: 1,
          name: 'Group 1',
          channel_count: 5,
          is_custom: true,
          m3u_account_count: 0,
        },
        {
          id: 2,
          name: 'Group 2',
          channel_count: 0,
          is_custom: false,
          m3u_account_count: 2,
        },
        {
          id: 3,
          name: 'Claimed Provider Group',
          channel_count: 0,
          is_custom: true,
          m3u_account_count: 1,
        },
      ];
      api.getChannelGroups.mockResolvedValue(mockGroups);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        await result.current.fetchChannelGroups();
      });

      expect(api.getChannelGroups).toHaveBeenCalledOnce();
      expect(result.current.channelGroups[1]).toMatchObject({
        hasChannels: true,
        hasM3UAccounts: false,
        canEdit: true,
        canDelete: false,
      });
      expect(result.current.channelGroups[2]).toMatchObject({
        hasChannels: false,
        hasM3UAccounts: true,
        canEdit: false,
        canDelete: false,
      });
      expect(result.current.channelGroups[3]).toMatchObject({
        hasChannels: false,
        hasM3UAccounts: true,
        canEdit: true,
        canDelete: false,
      });
    });
  });

  describe('fetchChannelProfiles', () => {
    it('should fetch and process channel profiles', async () => {
      const mockProfiles = [
        { id: '1', name: 'Profile 1', channels: [1, 2, 3] },
      ];
      api.getChannelProfiles.mockResolvedValue(mockProfiles);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        await result.current.fetchChannelProfiles();
      });

      expect(api.getChannelProfiles).toHaveBeenCalledOnce();
      expect(result.current.profiles['1'].channels).toBeInstanceOf(Set);
      expect(result.current.profiles['1'].channels.has(1)).toBe(true);
    });

    it('should reset selectedProfileId when the selected profile is gone', async () => {
      api.getChannelProfiles.mockResolvedValue([
        { id: 2, name: 'Still here', channels: [] },
      ]);

      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          selectedProfileId: '1',
          profiles: {
            0: { id: '0', name: 'All', channels: new Set() },
            1: { id: 1, name: 'Gone', channels: new Set() },
          },
        });
      });

      await act(async () => {
        await result.current.fetchChannelProfiles();
      });

      expect(result.current.selectedProfileId).toBe('0');
      expect(result.current.profiles['1']).toBeUndefined();
      expect(sessionStorage.setItem).toHaveBeenCalledWith(
        'channels-selected-profile-id',
        JSON.stringify('0')
      );
    });
  });

  describe('addChannel', () => {
    it('should add a new channel', async () => {
      const newChannel = { id: 3, uuid: 'uuid-3', name: 'Channel 3' };
      api.getChannelProfiles.mockResolvedValue([]);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        result.current.addChannel(newChannel);
      });

      expect(result.current.channels[3]).toEqual(newChannel);
      expect(result.current.channelsByUUID['uuid-3']).toBe(3);
    });
  });

  describe('updateChannel', () => {
    it('should update an existing channel', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          channels: { 1: { id: 1, uuid: 'uuid-1', name: 'Old Name' } },
          channelsByUUID: { 'uuid-1': 1 },
        });
      });

      const updatedChannel = { id: 1, uuid: 'uuid-1', name: 'New Name' };

      act(() => {
        result.current.updateChannel(updatedChannel);
      });

      expect(result.current.channels[1].name).toBe('New Name');
    });
  });

  describe('removeChannels', () => {
    it('should remove channels by IDs', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          channels: {
            1: { id: 1, uuid: 'uuid-1' },
            2: { id: 2, uuid: 'uuid-2' },
          },
          channelsByUUID: { 'uuid-1': 1, 'uuid-2': 2 },
        });
      });

      act(() => {
        result.current.removeChannels([1]);
      });

      expect(result.current.channels[1]).toBeUndefined();
      expect(result.current.channelsByUUID['uuid-1']).toBeUndefined();
      expect(result.current.channels[2]).toBeDefined();
    });
  });

  describe('channel groups operations', () => {
    it('should add a channel group', () => {
      const { result } = renderHook(() => useChannelsStore());
      const newGroup = { id: 1, name: 'New Group' };

      act(() => {
        result.current.addChannelGroup(newGroup);
      });

      expect(result.current.channelGroups[1]).toEqual(newGroup);
    });

    it('should update a channel group', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          channelGroups: { 1: { id: 1, name: 'Old Name' } },
        });
      });

      act(() => {
        result.current.updateChannelGroup({ id: 1, name: 'Updated Name' });
      });

      expect(result.current.channelGroups[1].name).toBe('Updated Name');
    });

    it('should remove a channel group', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          channelGroups: { 1: { id: 1, name: 'Group' } },
        });
      });

      act(() => {
        result.current.removeChannelGroup(1);
      });

      expect(result.current.channelGroups[1]).toBeUndefined();
    });
  });

  describe('profile operations', () => {
    it('should add a profile and select it', () => {
      const { result } = renderHook(() => useChannelsStore());
      const newProfile = { id: 1, name: 'Profile', channels: [1, 2] };

      act(() => {
        result.current.addProfile(newProfile);
      });

      expect(result.current.profiles['1'].channels).toBeInstanceOf(Set);
      expect(result.current.selectedProfileId).toBe('1');
      expect(sessionStorage.setItem).toHaveBeenCalledWith(
        'channels-selected-profile-id',
        JSON.stringify('1')
      );
    });

    it('should update a profile', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        result.current.updateProfile({
          id: '1',
          name: 'Updated',
          channels: [3],
        });
      });

      expect(result.current.profiles['1'].name).toBe('Updated');
    });

    it('should remove profiles and reset selected if needed', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          profiles: { 1: { id: '1' }, 2: { id: '2' } },
          selectedProfileId: '1',
        });
      });

      act(() => {
        result.current.removeProfiles(['1']);
      });

      expect(result.current.profiles['1']).toBeUndefined();
      expect(result.current.selectedProfileId).toBe('0');
      expect(sessionStorage.setItem).toHaveBeenCalledWith(
        'channels-selected-profile-id',
        JSON.stringify('0')
      );
    });

    it('should reset selected when deleted profile id is a number', () => {
      // Confirmation dialog passes profile.id from the API (number), while
      // selectedProfileId from the Select is always a string.
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          profiles: {
            0: { id: '0', name: 'All' },
            1: { id: 1, name: 'Selected' },
            2: { id: 2, name: 'Other' },
          },
          selectedProfileId: '1',
        });
      });

      act(() => {
        result.current.removeProfiles([1]);
      });

      expect(result.current.profiles['1']).toBeUndefined();
      expect(result.current.selectedProfileId).toBe('0');
      expect(sessionStorage.setItem).toHaveBeenCalledWith(
        'channels-selected-profile-id',
        JSON.stringify('0')
      );
    });
  });

  describe('setSelectedProfileId', () => {
    it('should update and persist selected profile id', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        result.current.setSelectedProfileId('5');
      });

      expect(result.current.selectedProfileId).toBe('5');
      expect(sessionStorage.setItem).toHaveBeenCalledWith(
        'channels-selected-profile-id',
        JSON.stringify('5')
      );
    });

    it('should fall back to All when given null or empty', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        result.current.setSelectedProfileId('5');
      });
      act(() => {
        result.current.setSelectedProfileId(null);
      });

      expect(result.current.selectedProfileId).toBe('0');
      expect(sessionStorage.setItem).toHaveBeenCalledWith(
        'channels-selected-profile-id',
        JSON.stringify('0')
      );
    });
  });

  describe('updateProfileChannels', () => {
    it('should add channels to profile', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          profiles: { 1: { id: '1', channels: new Set([1]) } },
        });
      });

      act(() => {
        result.current.updateProfileChannels([2, 3], '1', true);
      });

      expect(result.current.profiles['1'].channels.has(2)).toBe(true);
      expect(result.current.profiles['1'].channels.has(3)).toBe(true);
    });

    it('should remove channels from profile', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          profiles: { 1: { id: '1', channels: new Set([1, 2, 3]) } },
        });
      });

      act(() => {
        result.current.updateProfileChannels([2], '1', false);
      });

      expect(result.current.profiles['1'].channels.has(2)).toBe(false);
    });
  });

  describe('setChannelStats', () => {
    it('should update stats and show notifications for new channels', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          channels: { 1: { id: 1, name: 'Channel 1' } },
          channelsByUUID: { 'uuid-1': 1 },
          stats: { channels: [] },
        });
      });

      const newStats = {
        channels: [
          { channel_id: 'uuid-1', clients: [{ client_id: 'client-1' }] },
        ],
      };

      act(() => {
        result.current.setChannelStats(newStats);
      });

      expect(result.current.stats).toEqual(newStats);
      expect(showNotification).toHaveBeenCalled();
    });
  });

  describe('setTimeshiftStats', () => {
    const now = Date.now() / 1000;

    it('should show a notification when a new catch-up session starts', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        result.current.setTimeshiftStats({
          timeshift_sessions: [
            {
              session_id: 'session-1',
              channel_name: 'News HD',
              connections: [
                {
                  client_id: 'session-1',
                  ip_address: '1.2.3.4',
                  connected_at: now,
                },
              ],
            },
          ],
        });
      });

      expect(result.current.activeTimeshiftSessions).toHaveLength(1);
      expect(showNotification).toHaveBeenCalledWith(
        expect.objectContaining({
          title: 'Catch-up started',
          color: 'blue.5',
        })
      );
    });

    it('should show a notification when a catch-up session ends', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          activeTimeshiftSessions: [
            {
              session_id: 'session-1',
              channel_name: 'News HD',
              connections: [
                {
                  client_id: 'session-1',
                  ip_address: '1.2.3.4',
                  connected_at: now,
                },
              ],
            },
          ],
        });
      });

      act(() => {
        result.current.setTimeshiftStats({ timeshift_sessions: [] });
      });

      expect(result.current.activeTimeshiftSessions).toHaveLength(0);
      expect(showNotification).toHaveBeenCalledWith(
        expect.objectContaining({
          title: 'Catch-up ended',
          color: 'blue.5',
        })
      );
    });

    it('should not show start notifications for sessions already active on first poll', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          activeTimeshiftSessions: [
            {
              session_id: 'session-1',
              channel_name: 'News HD',
              connections: [
                {
                  client_id: 'session-1',
                  ip_address: '1.2.3.4',
                  connected_at: now - 3600,
                },
              ],
            },
          ],
        });
      });

      act(() => {
        result.current.setTimeshiftStats({
          timeshift_sessions: [
            {
              session_id: 'session-1',
              channel_name: 'News HD',
              connections: [
                {
                  client_id: 'session-1',
                  ip_address: '1.2.3.4',
                  connected_at: now - 3600,
                },
              ],
            },
          ],
        });
      });

      expect(showNotification).not.toHaveBeenCalled();
    });
  });

  describe('recordings operations', () => {
    it('should fetch recordings', async () => {
      const mockRecordings = [{ id: 1, title: 'Recording 1' }];
      api.getRecordings.mockResolvedValue(mockRecordings);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        await result.current.fetchRecordings();
      });

      expect(result.current.recordings).toEqual(mockRecordings);
    });

    it('keeps the newer recordings list when an older fetch resolves last', async () => {
      let resolveOlder;
      api.getRecordings.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOlder = resolve;
          })
      );
      api.getRecordings.mockResolvedValueOnce([{ id: 2 }]);

      const { result } = renderHook(() => useChannelsStore());

      let olderFetch;
      act(() => {
        olderFetch = result.current.fetchRecordings();
      });

      await act(async () => {
        await result.current.fetchRecordings();
      });

      expect(result.current.recordings).toEqual([{ id: 2 }]);

      await act(async () => {
        resolveOlder([{ id: 1 }]);
        await olderFetch;
      });

      expect(result.current.recordings).toEqual([{ id: 2 }]);
    });

    const guideRecording = (id, status = 'scheduled') => ({
      id,
      end_time: '2099-01-01T00:00:00Z',
      custom_properties: { status, program: { id: id * 10 } },
    });

    const deferred = () => {
      let resolve;
      const promise = new Promise((done) => {
        resolve = done;
      });
      return { promise, resolve };
    };

    it('merges guide recordings and keeps finished ones already loaded', async () => {
      const finished = guideRecording(1, 'completed');
      const removed = guideRecording(2);
      const restarted = guideRecording(3, 'interrupted');
      useChannelsStore.setState({
        recordings: [finished, removed, restarted],
      });
      const current = [guideRecording(3, 'recording'), guideRecording(4)];
      api.getRecordings.mockResolvedValue(current);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        await result.current.fetchGuideRecordings();
      });

      expect(api.getRecordings).toHaveBeenCalledWith({ forGuide: true });
      expect(result.current.recordings).toEqual([finished, ...current]);
    });

    it('leaves the list untouched when the guide has nothing to change', async () => {
      const loaded = [guideRecording(1, 'completed')];
      useChannelsStore.setState({ recordings: loaded });
      api.getRecordings.mockResolvedValue([]);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        await result.current.fetchGuideRecordings();
      });

      expect(result.current.recordings).toBe(loaded);
    });

    it('still applies a full list when a guide fetch starts after it', async () => {
      const full = deferred();
      const guide = deferred();
      api.getRecordings
        .mockReturnValueOnce(full.promise)
        .mockReturnValueOnce(guide.promise);
      const finished = guideRecording(1, 'completed');
      const pending = guideRecording(2);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        const fullFetch = result.current.fetchRecordings();
        const guideFetch = result.current.fetchGuideRecordings();
        guide.resolve([pending]);
        await guideFetch;
        full.resolve([finished, pending]);
        await fullFetch;
      });

      expect(result.current.recordings).toEqual([finished, pending]);
    });

    it('ignores a guide response older than a newer guide response', async () => {
      const older = deferred();
      const newer = deferred();
      api.getRecordings
        .mockReturnValueOnce(older.promise)
        .mockReturnValueOnce(newer.promise);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        const olderFetch = result.current.fetchGuideRecordings();
        const newerFetch = result.current.fetchGuideRecordings();
        newer.resolve([guideRecording(2)]);
        await newerFetch;
        older.resolve([guideRecording(1)]);
        await olderFetch;
      });

      expect(result.current.recordings).toEqual([guideRecording(2)]);
    });

    it('ignores a guide response older than an applied full list', async () => {
      const guide = deferred();
      api.getRecordings
        .mockReturnValueOnce(guide.promise)
        .mockResolvedValueOnce([guideRecording(2)]);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        const guideFetch = result.current.fetchGuideRecordings();
        await result.current.fetchRecordings();
        guide.resolve([guideRecording(1)]);
        await guideFetch;
      });

      expect(result.current.recordings).toEqual([guideRecording(2)]);
    });

    it('should remove a recording', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          recordings: [{ id: 1 }, { id: 2 }],
        });
      });

      act(() => {
        result.current.removeRecording(1);
      });

      expect(result.current.recordings).toHaveLength(1);
      expect(result.current.recordings[0].id).toBe(2);
    });
  });

  describe('recurring rules operations', () => {
    it('should fetch recurring rules', async () => {
      const mockRules = [{ id: 1, name: 'Rule 1' }];
      api.listRecurringRules.mockResolvedValue(mockRules);

      const { result } = renderHook(() => useChannelsStore());

      await act(async () => {
        await result.current.fetchRecurringRules();
      });

      expect(result.current.recurringRules).toEqual(mockRules);
    });

    it('should remove a recurring rule', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          recurringRules: [{ id: 1 }, { id: 2 }],
        });
      });

      act(() => {
        result.current.removeRecurringRule(1);
      });

      expect(result.current.recurringRules).toHaveLength(1);
    });
  });

  describe('helper methods', () => {
    it('should validate if channel group can be edited', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          channelGroups: {
            1: { id: 1, canEdit: true },
            2: { id: 2, canEdit: false },
          },
        });
      });

      expect(result.current.canEditChannelGroup(1)).toBe(true);
      expect(result.current.canEditChannelGroup(2)).toBe(false);
    });

    it('should validate if channel group can be deleted', () => {
      const { result } = renderHook(() => useChannelsStore());

      act(() => {
        useChannelsStore.setState({
          channelGroups: {
            1: { id: 1, canDelete: true },
            2: { id: 2, canDelete: false },
          },
        });
      });

      expect(result.current.canDeleteChannelGroup(1)).toBe(true);
      expect(result.current.canDeleteChannelGroup(2)).toBe(false);
    });
  });

  describe('triggerUpdate', () => {
    it('should update forceUpdate timestamp', () => {
      const { result } = renderHook(() => useChannelsStore());
      const initialUpdate = result.current.forceUpdate;

      act(() => {
        result.current.triggerUpdate();
      });

      expect(result.current.forceUpdate).not.toBe(initialUpdate);
    });
  });
});

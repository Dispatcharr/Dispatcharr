import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, beforeEach, vi } from 'vitest';
import usePlaylistsStore from '../playlists';
import api from '../../api';
import { resyncAll } from '../../utils/resync';

vi.mock('../../api');

describe('usePlaylistsStore', () => {
  beforeEach(() => {
    const { result } = renderHook(() => usePlaylistsStore());
    act(() => {
      result.current.playlists = [];
      result.current.profiles = {};
      result.current.refreshProgress = {};
      result.current.isLoading = false;
      result.current.error = null;
      result.current.profileSearchPreview = '';
      result.current.profileResult = '';
      result.current.editPlaylistId = null;
    });
    vi.clearAllMocks();
  });

  it('should initialize with default state', () => {
    const { result } = renderHook(() => usePlaylistsStore());

    expect(result.current.playlists).toEqual([]);
    expect(result.current.profiles).toEqual({});
    expect(result.current.refreshProgress).toEqual({});
    expect(result.current.isLoading).toBe(false);
    expect(result.current.error).toBe(null);
    expect(result.current.profileSearchPreview).toBe('');
    expect(result.current.profileResult).toBe('');
    expect(result.current.editPlaylistId).toBe(null);
  });

  it('should set edit playlist id', () => {
    const { result } = renderHook(() => usePlaylistsStore());

    act(() => {
      result.current.setEditPlaylistId('playlist1');
    });

    expect(result.current.editPlaylistId).toBe('playlist1');
  });

  it('should fetch playlist successfully', async () => {
    const mockPlaylist = {
      id: 'playlist1',
      name: 'Test Playlist',
      profiles: ['profile1', 'profile2'],
    };

    api.getPlaylist.mockResolvedValue(mockPlaylist);

    const { result } = renderHook(() => usePlaylistsStore());

    act(() => {
      result.current.playlists = [{ id: 'playlist1', name: 'Old Name' }];
    });

    await act(async () => {
      await result.current.fetchPlaylist('playlist1');
    });

    expect(api.getPlaylist).toHaveBeenCalledWith('playlist1');
    expect(result.current.playlists).toEqual([mockPlaylist]);
    expect(result.current.profiles).toEqual({
      playlist1: ['profile1', 'profile2'],
    });
    expect(result.current.isLoading).toBe(false);
    expect(result.current.error).toBe(null);
  });

  it('should handle fetch playlist error', async () => {
    const consoleErrorSpy = vi
      .spyOn(console, 'error')
      .mockImplementation(() => {});
    api.getPlaylist.mockRejectedValue(new Error('Network error'));

    const { result } = renderHook(() => usePlaylistsStore());

    await act(async () => {
      await result.current.fetchPlaylist('playlist1');
    });

    expect(result.current.error).toBe('Failed to load playlists.');
    expect(result.current.isLoading).toBe(false);
    consoleErrorSpy.mockRestore();
  });

  it('should fetch playlists successfully', async () => {
    const mockPlaylists = [
      { id: 'playlist1', name: 'Playlist 1', profiles: ['profile1'] },
      { id: 'playlist2', name: 'Playlist 2', profiles: ['profile2'] },
    ];

    api.getPlaylists.mockResolvedValue(mockPlaylists);

    const { result } = renderHook(() => usePlaylistsStore());

    await act(async () => {
      await result.current.fetchPlaylists();
    });

    expect(api.getPlaylists).toHaveBeenCalled();
    expect(result.current.playlists).toEqual(mockPlaylists);
    expect(result.current.profiles).toEqual({
      playlist1: ['profile1'],
      playlist2: ['profile2'],
    });
    expect(result.current.isLoading).toBe(false);
    expect(result.current.error).toBe(null);
  });

  it('should handle fetch playlists error', async () => {
    const consoleErrorSpy = vi
      .spyOn(console, 'error')
      .mockImplementation(() => {});
    api.getPlaylists.mockRejectedValue(new Error('Network error'));

    const { result } = renderHook(() => usePlaylistsStore());

    await act(async () => {
      await result.current.fetchPlaylists();
    });

    expect(result.current.error).toBe('Failed to load playlists.');
    expect(result.current.isLoading).toBe(false);
    consoleErrorSpy.mockRestore();
  });

  it('should add playlist', () => {
    const { result } = renderHook(() => usePlaylistsStore());
    const newPlaylist = {
      id: 'playlist1',
      name: 'New Playlist',
      profiles: ['profile1'],
    };

    act(() => {
      result.current.addPlaylist(newPlaylist);
    });

    expect(result.current.playlists).toEqual([newPlaylist]);
    expect(result.current.profiles).toEqual({ playlist1: ['profile1'] });
  });

  it('should update playlist', () => {
    const { result } = renderHook(() => usePlaylistsStore());
    const existingPlaylist = {
      id: 'playlist1',
      name: 'Old Name',
      profiles: ['profile1'],
    };
    const updatedPlaylist = {
      id: 'playlist1',
      name: 'New Name',
      profiles: ['profile1', 'profile2'],
    };

    act(() => {
      result.current.playlists = [existingPlaylist];
      result.current.profiles = { playlist1: ['profile1'] };
    });

    act(() => {
      result.current.updatePlaylist(updatedPlaylist);
    });

    expect(result.current.playlists).toEqual([updatedPlaylist]);
    expect(result.current.profiles).toEqual({
      playlist1: ['profile1', 'profile2'],
    });
  });

  it('should update profiles', () => {
    const { result } = renderHook(() => usePlaylistsStore());

    act(() => {
      result.current.profiles = { playlist1: ['profile1'] };
    });

    act(() => {
      result.current.updateProfiles('playlist1', [
        'profile1',
        'profile2',
        'profile3',
      ]);
    });

    expect(result.current.profiles).toEqual({
      playlist1: ['profile1', 'profile2', 'profile3'],
    });
  });

  it('should remove playlists and their profiles', () => {
    const { result } = renderHook(() => usePlaylistsStore());

    act(() => {
      result.current.addPlaylist({
        id: 'playlist1',
        name: 'Playlist 1',
        profiles: ['profile1'],
      });
      result.current.addPlaylist({
        id: 'playlist2',
        name: 'Playlist 2',
        profiles: ['profile2'],
      });
      result.current.addPlaylist({
        id: 'playlist3',
        name: 'Playlist 3',
        profiles: ['profile3'],
      });
    });

    act(() => {
      result.current.removePlaylists(['playlist1', 'playlist3']);
    });

    expect(result.current.playlists).toEqual([
      { id: 'playlist2', name: 'Playlist 2', profiles: ['profile2'] },
    ]);
    expect(result.current.profiles).toEqual({ playlist2: ['profile2'] });
    expect(result.current.profiles.playlist1).toBeUndefined();
    expect(result.current.profiles.playlist3).toBeUndefined();
  });

  it('should set refresh progress with two parameters', () => {
    const { result } = renderHook(() => usePlaylistsStore());
    const progressData = { action: 'refreshing', progress: 50 };

    act(() => {
      result.current.setRefreshProgress('account1', progressData);
    });

    expect(result.current.refreshProgress).toEqual({ account1: progressData });
  });

  it('should set refresh progress with WebSocket data', () => {
    const { result } = renderHook(() => usePlaylistsStore());
    const wsData = { account: 'account1', action: 'refreshing', progress: 50 };

    act(() => {
      result.current.setRefreshProgress(wsData);
    });

    expect(result.current.refreshProgress).toEqual({ account1: wsData });
  });

  it('should preserve initializing status until real progress', () => {
    const { result } = renderHook(() => usePlaylistsStore());

    act(() => {
      result.current.refreshProgress = {
        account1: { action: 'initializing', progress: 0 },
      };
    });

    act(() => {
      result.current.setRefreshProgress({ account: 'account1', progress: 0 });
    });

    expect(result.current.refreshProgress.account1.action).toBe('initializing');

    act(() => {
      result.current.setRefreshProgress({
        account: 'account1',
        action: 'refreshing',
        progress: 25,
      });
    });

    expect(result.current.refreshProgress.account1.action).toBe('refreshing');
  });

  it('should remove refresh progress', () => {
    const { result } = renderHook(() => usePlaylistsStore());

    act(() => {
      result.current.refreshProgress = {
        account1: { action: 'refreshing', progress: 50 },
        account2: { action: 'refreshing', progress: 75 },
      };
    });

    act(() => {
      result.current.removeRefreshProgress('account1');
    });

    expect(result.current.refreshProgress).toEqual({
      account2: { action: 'refreshing', progress: 75 },
    });
  });

  describe('setPlaylistStatus', () => {
    it('merges only status fields and returns the previous values', () => {
      const { result } = renderHook(() => usePlaylistsStore());
      act(() => {
        usePlaylistsStore.setState({
          playlists: [
            { id: 1, server_url: 'http://new', status: 'error', last_message: 'boom' },
            { id: 2, server_url: 'http://other', status: 'success', last_message: 'ok' },
          ],
        });
      });

      let previous;
      act(() => {
        previous = result.current.setPlaylistStatus(1, {
          status: 'fetching',
          last_message: 'Refresh in progress...',
        });
      });

      expect(previous).toEqual({ status: 'error', last_message: 'boom' });
      expect(result.current.playlists[0]).toEqual({
        id: 1,
        server_url: 'http://new',
        status: 'fetching',
        last_message: 'Refresh in progress...',
      });
      expect(result.current.playlists[1].status).toBe('success');
    });

    it('does not discard fields updated since a stale render', () => {
      const { result } = renderHook(() => usePlaylistsStore());
      act(() => {
        usePlaylistsStore.setState({
          playlists: [{ id: 1, server_url: 'http://old', status: 'success', last_message: 'ok' }],
        });
      });
      // Another path (e.g. the edit form) updates the URL after the render
      // a memoized handler captured.
      act(() => {
        result.current.updatePlaylist({ id: 1, server_url: 'http://edited', status: 'success', last_message: 'ok' });
      });
      act(() => {
        result.current.setPlaylistStatus(1, { status: 'fetching', last_message: 'x' });
      });
      expect(result.current.playlists[0].server_url).toBe('http://edited');
    });

    it('returns null and changes nothing for an unknown playlist', () => {
      const { result } = renderHook(() => usePlaylistsStore());
      act(() => {
        usePlaylistsStore.setState({ playlists: [{ id: 1, status: 'success' }] });
      });
      let previous;
      act(() => {
        previous = result.current.setPlaylistStatus(99, { status: 'fetching', last_message: 'x' });
      });
      expect(previous).toBeNull();
      expect(result.current.playlists).toEqual([{ id: 1, status: 'success' }]);
    });
  });

  describe('resync registration', () => {
    it('refetches playlists then reconciles progress when resyncAll runs', async () => {
      api.getPlaylists.mockResolvedValue([{ id: 2, status: 'success', profiles: [] }]);
      usePlaylistsStore.setState({
        refreshProgress: { 2: { action: 'initializing', progress: 0 } },
      });

      await resyncAll({ force: true });

      expect(api.getPlaylists).toHaveBeenCalled();
      expect(usePlaylistsStore.getState().refreshProgress).toEqual({});
    });
  });

  describe('reconcileRefreshProgress', () => {
    it('drops entries whose playlist is not fetching or parsing', () => {
      const { result } = renderHook(() => usePlaylistsStore());
      act(() => {
        usePlaylistsStore.setState({
          playlists: [
            { id: 1, status: 'success' },
            { id: 2, status: 'fetching' },
            { id: 3, status: 'parsing' },
            { id: 4, status: 'error' },
          ],
          refreshProgress: {
            1: { action: 'initializing', progress: 0 },
            2: { action: 'downloading', progress: 40 },
            3: { action: 'parsing', progress: 10 },
            4: { action: 'error', progress: 0 },
            99: { action: 'initializing', progress: 0 },
          },
        });
      });

      act(() => {
        result.current.reconcileRefreshProgress();
      });

      expect(Object.keys(result.current.refreshProgress).sort()).toEqual(['2', '3']);
    });

    it('keeps the same state object when nothing needs removal', () => {
      const { result } = renderHook(() => usePlaylistsStore());
      act(() => {
        usePlaylistsStore.setState({
          playlists: [{ id: 2, status: 'fetching' }],
          refreshProgress: { 2: { action: 'downloading', progress: 40 } },
        });
      });
      const before = usePlaylistsStore.getState().refreshProgress;
      act(() => {
        result.current.reconcileRefreshProgress();
      });
      expect(usePlaylistsStore.getState().refreshProgress).toBe(before);
    });
  });

  it('should set profile preview', () => {
    const { result } = renderHook(() => usePlaylistsStore());

    act(() => {
      result.current.setProfilePreview('search text', 'result data');
    });

    expect(result.current.profileSearchPreview).toBe('search text');
    expect(result.current.profileResult).toBe('result data');
  });
});

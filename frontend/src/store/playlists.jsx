import { create } from 'zustand';
import api from '../api';
import { registerResync } from '../utils/resync';

const usePlaylistsStore = create((set, get) => ({
  playlists: [],
  profiles: {},
  refreshProgress: {},
  isLoading: false,
  error: null,

  profileSearchPreview: '',
  profileResult: '',

  // Add a state variable to trigger M3U editing
  editPlaylistId: null,

  setEditPlaylistId: (id) =>
    set((state) => ({
      editPlaylistId: id,
    })),

  fetchPlaylist: async (id) => {
    set({ isLoading: true, error: null });
    try {
      const playlist = await api.getPlaylist(id);
      set((state) => ({
        playlists: state.playlists.map((p) => (p.id == id ? playlist : p)),
        isLoading: false,
        profiles: {
          ...state.profiles,
          [id]: playlist.profiles,
        },
      }));

      return playlist;
    } catch (error) {
      console.error('Failed to fetch playlists:', error);
      set({ error: 'Failed to load playlists.', isLoading: false });
    }
  },

  fetchPlaylists: async () => {
    set({ isLoading: true, error: null });
    try {
      const playlists = await api.getPlaylists();
      set({
        playlists: playlists,
        isLoading: false,
        profiles: playlists.reduce((acc, playlist) => {
          acc[playlist.id] = playlist.profiles;
          return acc;
        }, {}),
      });
    } catch (error) {
      console.error('Failed to fetch playlists:', error);
      set({ error: 'Failed to load playlists.', isLoading: false });
    }
  },

  addPlaylist: (newPlaylist) =>
    set((state) => ({
      playlists: [...state.playlists, newPlaylist],
      profiles: {
        ...state.profiles,
        [newPlaylist.id]: newPlaylist.profiles,
      },
    })),

  updatePlaylist: (playlist) =>
    set((state) => ({
      playlists: state.playlists.map((pl) =>
        pl.id === playlist.id ? playlist : pl
      ),
      profiles: {
        ...state.profiles,
        [playlist.id]: playlist.profiles,
      },
    })),

  updateProfiles: (playlistId, profiles) =>
    set((state) => ({
      profiles: {
        ...state.profiles,
        [playlistId]: profiles,
      },
    })),

  removePlaylists: (playlistIds) =>
    set((state) => {
      const updatedProfiles = { ...state.profiles };
      playlistIds.forEach((id) => delete updatedProfiles[id]);
      return {
        playlists: state.playlists.filter(
          (playlist) => !playlistIds.includes(playlist.id)
        ),
        profiles: updatedProfiles,
      };
    }),

  setRefreshProgress: (accountIdOrData, data) =>
    set((state) => {
      // If called with two parameters, it's the direct setter
      if (data !== undefined) {
        return {
          refreshProgress: {
            ...state.refreshProgress,
            [accountIdOrData]: data,
          },
        };
      }

      // If called with WebSocket data, preserve 'initializing' status
      // until we get a real progress update from the server
      const accountId = accountIdOrData.account;
      const existingProgress = state.refreshProgress[accountId];

      // Don't replace 'initializing' status with empty/early server messages
      if (
        existingProgress &&
        existingProgress.action === 'initializing' &&
        accountIdOrData.progress === 0
      ) {
        return state; // Keep showing 'initializing' until real progress comes
      }

      return {
        refreshProgress: {
          ...state.refreshProgress,
          [accountId]: accountIdOrData,
        },
      };
    }),

  // Merge status fields into the live store entry without replacing the
  // entire object. Returns the previous values.
  setPlaylistStatus: (id, { status, last_message }) => {
    const prev = get().playlists.find((p) => p.id === id);
    if (!prev) return null;
    set((state) => ({
      playlists: state.playlists.map((p) =>
        p.id === id ? { ...p, status, last_message } : p
      ),
    }));
    return { status: prev.status, last_message: prev.last_message };
  },

  // Drop client-side progress entries the server no longer considers active
  // (e.g. after a missed websocket event or a failed refresh request), so
  // they stop masking the real status/message from the API.
  reconcileRefreshProgress: () =>
    set((state) => {
      const active = new Set(
        state.playlists
          .filter((p) => ['fetching', 'parsing'].includes(p.status))
          .map((p) => String(p.id))
      );
      const kept = Object.fromEntries(
        Object.entries(state.refreshProgress).filter(([id]) => active.has(id))
      );
      return Object.keys(kept).length ===
        Object.keys(state.refreshProgress).length
        ? state
        : { refreshProgress: kept };
    }),

  removeRefreshProgress: (id) =>
    set((state) => {
      const updatedProgress = { ...state.refreshProgress };
      delete updatedProgress[id];

      return {
        refreshProgress: updatedProgress,
      };
    }),

  setProfilePreview: (profileSearchPreview, profileResult) =>
    set((state) => ({
      profileSearchPreview,
      profileResult,
    })),
}));

// Catch up after missed WebSocket events (reconnect / long-hidden tab):
// reload playlists, then drop progress entries the server no longer reports
// as active so they stop masking the real status.
registerResync('playlists', async () => {
  await usePlaylistsStore.getState().fetchPlaylists();
  usePlaylistsStore.getState().reconcileRefreshProgress();
});

export default usePlaylistsStore;

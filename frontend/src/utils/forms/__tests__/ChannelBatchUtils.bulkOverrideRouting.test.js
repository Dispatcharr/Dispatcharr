// @vitest-environment jsdom
import { describe, it, expect, beforeEach, vi } from 'vitest';

// Mock API.bulkUpdateChannels so we can assert on the body shape the
// helper sends. We're testing routing logic, not network behavior.
vi.mock('../../../api.js', () => ({
  default: {
    bulkUpdateChannels: vi.fn(async (body) => ({ ok: true, body })),
    updateChannels: vi.fn(),
    getChannel: vi.fn(),
  },
}));

import { updateChannelsWithOverrideRouting } from '../ChannelBatchUtils.js';
import API from '../../../api.js';

describe('updateChannelsWithOverrideRouting (manual finding #4)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('routes override-able fields to override.X for auto-created channels', async () => {
    // User-reported: bulk-edit "name" on auto-channels lost the change
    // on next sync because it wrote Channel.name (raw) instead of
    // override.name. The Pencil indicator never appeared because no
    // override row was created.
    const channelsById = {
      1: { id: 1, auto_created: true },
      2: { id: 2, auto_created: true },
    };
    await updateChannelsWithOverrideRouting(
      [1, 2],
      { name: 'BulkRename' },
      channelsById
    );

    expect(API.bulkUpdateChannels).toHaveBeenCalledTimes(1);
    const body = API.bulkUpdateChannels.mock.calls[0][0];
    expect(body).toEqual([
      { id: 1, override: { name: 'BulkRename' } },
      { id: 2, override: { name: 'BulkRename' } },
    ]);
  });

  it('routes is_radio to the override on auto-created and raw on manual channels', async () => {
    const channelsById = {
      1: { id: 1, auto_created: true },
      2: { id: 2, auto_created: false },
    };
    await updateChannelsWithOverrideRouting(
      [1, 2],
      { is_radio: false },
      channelsById
    );
    const body = API.bulkUpdateChannels.mock.calls[0][0];
    expect(body).toEqual([
      { id: 1, override: { is_radio: false } },
      { id: 2, is_radio: false },
    ]);
  });

  it('keeps raw Channel.X writes for manual channels (auto_created=false)', async () => {
    const channelsById = {
      1: { id: 1, auto_created: false },
    };
    await updateChannelsWithOverrideRouting(
      [1],
      { name: 'ManualRename' },
      channelsById
    );
    const body = API.bulkUpdateChannels.mock.calls[0][0];
    expect(body).toEqual([{ id: 1, name: 'ManualRename' }]);
  });

  it('splits a mixed selection: auto-created → override, manual → raw', async () => {
    const channelsById = {
      1: { id: 1, auto_created: true },
      2: { id: 2, auto_created: false },
      3: { id: 3, auto_created: true },
    };
    await updateChannelsWithOverrideRouting(
      [1, 2, 3],
      { name: 'Mixed', tvg_id: 'mixed.tvg' },
      channelsById
    );
    const body = API.bulkUpdateChannels.mock.calls[0][0];
    expect(body).toEqual([
      { id: 1, override: { name: 'Mixed', tvg_id: 'mixed.tvg' } },
      { id: 2, name: 'Mixed', tvg_id: 'mixed.tvg' },
      { id: 3, override: { name: 'Mixed', tvg_id: 'mixed.tvg' } },
    ]);
  });

  it('always-raw fields (hidden_from_output, user_level, is_adult) bypass override routing', async () => {
    // hidden_from_output is a status flag, not a value override - it goes to
    // Channel.hidden_from_output directly even on auto-created channels.
    const channelsById = {
      1: { id: 1, auto_created: true },
    };
    await updateChannelsWithOverrideRouting(
      [1],
      { hidden_from_output: true, name: 'Renamed' },
      channelsById
    );
    const body = API.bulkUpdateChannels.mock.calls[0][0];
    expect(body).toEqual([
      { id: 1, hidden_from_output: true, override: { name: 'Renamed' } },
    ]);
  });

  it('resolves off-page channels before choosing override routing', async () => {
    API.getChannel.mockResolvedValue({ id: 99, auto_created: true });
    await updateChannelsWithOverrideRouting(
      [99],
      { name: 'Defensive' },
      {} // empty lookup
    );
    const body = API.bulkUpdateChannels.mock.calls[0][0];
    expect(API.getChannel).toHaveBeenCalledWith(99, { includeStreams: false });
    expect(body).toEqual([{ id: 99, override: { name: 'Defensive' } }]);
  });
  it('does not bulk-write if a selected channel cannot be resolved', async () => {
    API.getChannel.mockResolvedValue(null);
    await expect(
      updateChannelsWithOverrideRouting([99], { name: 'Unsafe' }, {})
    ).rejects.toThrow('Could not resolve');
    expect(API.bulkUpdateChannels).not.toHaveBeenCalled();
  });
  it('does not need metadata reads for exclusively non-overridable fields', async () => {
    await updateChannelsWithOverrideRouting(
      [99],
      { hidden_from_output: true },
      {}
    );
    expect(API.getChannel).not.toHaveBeenCalled();
    expect(API.bulkUpdateChannels).toHaveBeenCalledWith([
      { id: 99, hidden_from_output: true },
    ]);
  });
});

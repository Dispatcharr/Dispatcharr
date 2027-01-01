import { beforeEach, describe, expect, it, vi } from 'vitest';
import API from '../../../api.js';
import { linkSelectedStreams } from '../StreamsTableUtils.js';

vi.mock('../../../api.js', () => ({
  default: {
    getStreams: vi.fn(),
    getChannelStreams: vi.fn(),
    addStreamsToChannel: vi.fn(),
  },
}));

describe('cross-page stream linking', () => {
  beforeEach(() => vi.resetAllMocks());

  it('resolves missing IDs and preserves the selected order and off-page destination membership', async () => {
    const first = { id: 1 };
    const second = { id: 2 };
    const existing = [{ id: 10 }];
    API.getStreams.mockResolvedValue([first]);
    API.getChannelStreams.mockResolvedValue(existing);
    await linkSelectedStreams(9, [1, 2], [second]);
    expect(API.getStreams).toHaveBeenCalledWith([1]);
    expect(API.getChannelStreams).toHaveBeenCalledWith(9);
    expect(API.addStreamsToChannel).toHaveBeenCalledWith(9, existing, [
      first,
      second,
    ]);
  });

  it('does not write a partial selection when a stream was removed or a read fails', async () => {
    API.getStreams.mockResolvedValue([]);
    await expect(
      linkSelectedStreams(9, [1, 2], [{ id: 2 }], [])
    ).rejects.toThrow('no longer available');
    expect(API.addStreamsToChannel).not.toHaveBeenCalled();
    API.getStreams.mockResolvedValue(undefined);
    await expect(linkSelectedStreams(9, [1], [], [])).rejects.toThrow(
      'Could not load selected streams'
    );
    expect(API.addStreamsToChannel).not.toHaveBeenCalled();
  });

  it('refuses an unknown destination membership rather than replacing it with an empty list', async () => {
    API.getChannelStreams.mockResolvedValue(undefined);
    await expect(linkSelectedStreams(9, [1], [{ id: 1 }])).rejects.toThrow(
      'destination'
    );
    expect(API.addStreamsToChannel).not.toHaveBeenCalled();
  });
});

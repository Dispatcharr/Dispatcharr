import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  EditableEPGCell,
  EditableGroupCell,
  EditableLogoCell,
} from '../EditableCell';
import { updateChannel } from '../../../../utils/forms/ChannelUtils.js';
import { showNotification } from '../../../../utils/notificationUtils.js';

vi.mock('../../../../store/channelsTable', () => ({
  default: (select) => select({ isUnlocked: true }),
}));
vi.mock('../../../../store/logos', () => ({
  default: (select) =>
    select({ channelLogos: { 1: { id: 1, name: 'Original logo' } } }),
}));
vi.mock('../../../../utils/forms/ChannelUtils.js', () => ({
  updateChannel: vi.fn(),
  requeryChannels: vi.fn(),
}));
vi.mock('../../../../utils/notificationUtils.js', () => ({
  showNotification: vi.fn(),
}));
vi.mock('../../../../utils/tables/ChannelsTableUtils.js', () => ({
  buildInlinePatch: (row, field, value) => ({ id: row.id, [field]: value }),
  getEpgOptions: () => [],
  getLogoOptions: () => [],
}));
vi.mock('@mantine/core', () => ({
  Box: ({ children, onClick }) => <div onClick={onClick}>{children}</div>,
  Tooltip: ({ children }) => children,
  Skeleton: () => <span>Loading</span>,
  Select: ({ onChange }) => (
    <button onClick={() => onChange('2')}>Choose replacement</button>
  ),
  TextInput: () => null,
  NumberInput: () => null,
}));

describe('rejected inline selection saves', () => {
  beforeEach(() => vi.resetAllMocks());
  for (const field of ['channel_group_id', 'epg_data_id', 'logo_id']) {
    it(`notifies the actual ${field} error without an undefined column reference`, async () => {
      const row = {
        original: { id: 1, channel_group_id: 1, epg_data_id: 1, logo_id: 1 },
      };
      updateChannel.mockRejectedValue({
        body: { [field]: ['Rejected fixture value'] },
      });
      if (field === 'channel_group_id')
        render(
          <EditableGroupCell
            row={row}
            channelGroups={{ 1: { id: 1, name: 'Original group' } }}
          />
        );
      if (field === 'epg_data_id')
        render(
          <EditableEPGCell
            row={row}
            getValue={() => 1}
            tvgsLoaded
            tvgsById={{
              1: {
                id: 1,
                name: 'Original EPG',
                tvg_id: 'Original.epg',
                epg_source: 1,
              },
            }}
            epgs={{ 1: { id: 1, name: 'Fixture source' } }}
          />
        );
      if (field === 'logo_id')
        render(
          <EditableLogoCell
            row={row}
            getValue={() => 1}
            LazyLogo={() => <span>Original logo</span>}
          />
        );
      fireEvent.click(screen.getByText(/Original/));
      fireEvent.click(
        screen.getByRole('button', { name: 'Choose replacement' })
      );
      await waitFor(() =>
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({
            title: 'Edit not saved',
            message: 'Rejected fixture value',
            color: 'red',
          })
        )
      );
      expect(updateChannel).toHaveBeenCalledWith({ id: 1, [field]: 2 });
    });
  }
});

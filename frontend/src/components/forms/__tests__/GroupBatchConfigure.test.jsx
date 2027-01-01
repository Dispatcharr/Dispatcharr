import { render, screen, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../../../store/channels', () => ({ default: vi.fn() }));

vi.mock('@mantine/core', () => ({
  Button: ({ children, onClick, disabled }) => (
    <button onClick={onClick} disabled={disabled}>
      {children}
    </button>
  ),
  Checkbox: ({ label, checked, onChange }) => (
    <label>
      <input
        type="checkbox"
        aria-label={label}
        checked={checked}
        onChange={onChange}
      />
      {label}
    </label>
  ),
  Divider: ({ label }) => <div>{label}</div>,
  Flex: ({ children }) => <div>{children}</div>,
  Group: ({ children }) => <div>{children}</div>,
  Modal: ({ opened, title, children }) =>
    opened ? (
      <div data-testid="modal">
        <div>{title}</div>
        {children}
      </div>
    ) : null,
  MultiSelect: ({ placeholder, value, onChange, data }) => (
    <select
      multiple
      data-testid="profile-multiselect"
      data-placeholder={placeholder}
      value={value}
      onChange={(e) =>
        onChange(Array.from(e.target.selectedOptions, (o) => o.value))
      }
    >
      {data.map((o) => (
        <option key={o.value} value={o.value}>
          {o.label}
        </option>
      ))}
    </select>
  ),
  Select: ({ label, description, value, onChange, data }) => (
    <div>
      {description && <span>{description}</span>}
      <select
        aria-label={label}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      >
        {data.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
    </div>
  ),
  Stack: ({ children }) => <div>{children}</div>,
  Text: ({ children }) => <span>{children}</span>,
}));

// ── Imports after mocks ────────────────────────────────────────────────────────
import useChannelsStore from '../../../store/channels';
import GroupBatchConfigure from '../GroupBatchConfigure.jsx';
import {
  DEFAULT_VALUE,
  NO_CHANGE,
} from '../../../utils/forms/GroupBatchConfigureUtils.js';

describe('GroupBatchConfigure', () => {
  let props;

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useChannelsStore).mockImplementation((sel) =>
      sel({
        profiles: {
          1: { id: 1, name: 'Main' },
          2: { id: 2, name: 'Kids' },
        },
      })
    );
    props = {
      opened: true,
      groupCount: 3,
      onClose: vi.fn(),
      onApply: vi.fn(),
      epgSources: [{ id: 5, name: 'Guide', source_type: 'xmltv' }],
      channelGroups: { 9: { id: 9, name: 'Other' } },
      streamProfiles: [{ id: 2, name: 'ffmpeg' }],
      channelLogos: { 4: { id: 4, name: 'My logo' } },
      logosLoading: false,
      ensureLogosLoaded: vi.fn(),
    };
  });

  const renderForm = (extra = {}) =>
    render(<GroupBatchConfigure {...props} {...extra} />);

  // Chooses an option by its visible text, the way a user would.
  const pick = (label, optionText) => {
    const select = screen.getByLabelText(label);
    const option = within(select).getByText(optionText);
    fireEvent.change(select, { target: { value: option.value } });
  };

  const applyButton = (count = 3) =>
    screen.getByRole('button', {
      name: `Apply to ${count} ${count === 1 ? 'group' : 'groups'}`,
    });

  describe('rendering', () => {
    it('renders nothing when closed', () => {
      renderForm({ opened: false });
      expect(screen.queryByTestId('modal')).not.toBeInTheDocument();
    });

    it('shows the group count in the title and apply button', () => {
      renderForm();
      expect(screen.getByText('Configure 3 groups')).toBeInTheDocument();
      expect(applyButton()).toBeInTheDocument();
    });

    it('uses singular wording for one group', () => {
      renderForm({ groupCount: 1 });
      expect(screen.getByText('Configure 1 group')).toBeInTheDocument();
      expect(applyButton(1)).toBeInTheDocument();
    });

    it('starts with no changes and apply disabled', () => {
      renderForm();
      expect(screen.getByText('No changes selected')).toBeInTheDocument();
      expect(applyButton()).toBeDisabled();
    });

    it('starts every field at no change', () => {
      renderForm();
      [
        'Channel numbering mode',
        'Compact numbering',
        'EPG source',
        'Custom logo',
        'Override channel group',
        'Stream profile',
        'Channel profiles',
        'Channel sort order',
      ].forEach((label) => {
        expect(screen.getByLabelText(label)).toHaveValue(NO_CHANGE);
      });
    });

    it('builds the options from the loaded sources', () => {
      renderForm();
      expect(
        within(screen.getByLabelText('EPG source')).getByText('Guide (XMLTV)')
      ).toBeInTheDocument();
      expect(
        within(screen.getByLabelText('Custom logo')).getByText('My logo')
      ).toBeInTheDocument();
      expect(
        within(screen.getByLabelText('Override channel group')).getByText(
          'Other'
        )
      ).toBeInTheDocument();
      expect(
        within(screen.getByLabelText('Stream profile')).getByText('ffmpeg')
      ).toBeInTheDocument();
    });

    it('offers a reset to default for each clearable field', () => {
      renderForm();
      expect(
        within(screen.getByLabelText('EPG source')).getByText(
          'Auto-match (default)'
        )
      ).toBeInTheDocument();
      expect(
        within(screen.getByLabelText('Custom logo')).getByText(
          'Stream logo (default)'
        )
      ).toBeInTheDocument();
      expect(
        within(screen.getByLabelText('Override channel group')).getByText(
          'Source group (default)'
        )
      ).toBeInTheDocument();
      expect(
        within(screen.getByLabelText('Stream profile')).getByText(
          'Account default'
        )
      ).toBeInTheDocument();
    });
  });

  describe('opening', () => {
    it('loads logos when it opens', () => {
      renderForm();
      expect(props.ensureLogosLoaded).toHaveBeenCalled();
    });

    it('does not load logos while closed', () => {
      renderForm({ opened: false });
      expect(props.ensureLogosLoaded).not.toHaveBeenCalled();
    });

    it('resets the form each time it opens', () => {
      const { rerender } = renderForm();
      pick('Compact numbering', 'On');
      expect(
        screen.getByText('Changing: Compact numbering')
      ).toBeInTheDocument();
      rerender(<GroupBatchConfigure {...props} opened={false} />);
      rerender(<GroupBatchConfigure {...props} opened={true} />);
      expect(screen.getByText('No changes selected')).toBeInTheDocument();
    });
  });

  describe('editing', () => {
    it('lists changed fields and enables apply', () => {
      renderForm();
      pick('Compact numbering', 'On');
      pick('Channel sort order', 'Name');
      expect(
        screen.getByText('Changing: Channel sort order, Compact numbering')
      ).toBeInTheDocument();
      expect(applyButton()).not.toBeDisabled();
    });

    it('counts a reset to default as a change', () => {
      renderForm();
      pick('EPG source', 'Auto-match (default)');
      expect(screen.getByText('Changing: EPG source')).toBeInTheDocument();
      expect(applyButton()).not.toBeDisabled();
    });

    it('only offers specific profiles after choosing that mode', () => {
      renderForm();
      expect(
        screen.queryByTestId('profile-multiselect')
      ).not.toBeInTheDocument();
      pick('Channel profiles', 'Specific profiles...');
      expect(screen.getByTestId('profile-multiselect')).toHaveAttribute(
        'data-placeholder',
        'Select profiles'
      );
    });

    it('does not count specific profiles with none picked as a change', () => {
      renderForm();
      pick('Channel profiles', 'Specific profiles...');
      expect(screen.getByText('No changes selected')).toBeInTheDocument();
      expect(applyButton()).toBeDisabled();
    });

    it('counts specific profiles once some are picked', () => {
      renderForm();
      pick('Channel profiles', 'Specific profiles...');
      fireEvent.change(screen.getByTestId('profile-multiselect'), {
        target: { value: '1' },
      });
      expect(
        screen.getByText('Changing: Channel profiles')
      ).toBeInTheDocument();
    });

    it('clears picked profiles when the profile mode changes', () => {
      renderForm();
      pick('Channel profiles', 'Specific profiles...');
      fireEvent.change(screen.getByTestId('profile-multiselect'), {
        target: { value: '1' },
      });
      pick('Channel profiles', 'No profiles');
      pick('Channel profiles', 'Specific profiles...');
      expect(screen.getByText('No changes selected')).toBeInTheDocument();
    });

    it('offers the reverse option only when a sort order is chosen', () => {
      renderForm();
      expect(
        screen.queryByLabelText('Reverse sort order')
      ).not.toBeInTheDocument();
      pick('Channel sort order', 'Name');
      expect(screen.getByLabelText('Reverse sort order')).toBeInTheDocument();
      pick('Channel sort order', 'Provider order (default)');
      expect(
        screen.queryByLabelText('Reverse sort order')
      ).not.toBeInTheDocument();
    });
  });

  describe('actions', () => {
    it('calls onClose from Cancel without applying', () => {
      renderForm();
      fireEvent.click(screen.getByText('Cancel'));
      expect(props.onClose).toHaveBeenCalled();
      expect(props.onApply).not.toHaveBeenCalled();
    });

    it('applies only the changed values, leaving the rest at no change', () => {
      renderForm();
      pick('Stream profile', 'ffmpeg');
      fireEvent.click(applyButton());
      expect(props.onApply).toHaveBeenCalledTimes(1);
      const values = props.onApply.mock.calls[0][0];
      expect(values.streamProfile).toBe('2');
      expect(values.epg).toBe(NO_CHANGE);
      expect(values.profileMode).toBe(NO_CHANGE);
      expect(values.sortOrder).toBe(NO_CHANGE);
    });

    it('applies a reset to default as the default marker', () => {
      renderForm();
      pick('Custom logo', 'Stream logo (default)');
      fireEvent.click(applyButton());
      expect(props.onApply.mock.calls[0][0].logo).toBe(DEFAULT_VALUE);
    });

    it('applies the chosen sort order with the reverse flag', () => {
      renderForm();
      pick('Channel sort order', 'TVG ID');
      fireEvent.click(screen.getByLabelText('Reverse sort order'));
      fireEvent.click(applyButton());
      const values = props.onApply.mock.calls[0][0];
      expect(values.sortOrder).toBe('tvg_id');
      expect(values.sortReverse).toBe(true);
    });

    it('applies the picked profiles', () => {
      renderForm();
      pick('Channel profiles', 'Specific profiles...');
      fireEvent.change(screen.getByTestId('profile-multiselect'), {
        target: { value: '2' },
      });
      fireEvent.click(applyButton());
      const values = props.onApply.mock.calls[0][0];
      expect(values.profileMode).toBe('specific');
      expect(values.profileIds).toEqual(['2']);
    });
  });
});

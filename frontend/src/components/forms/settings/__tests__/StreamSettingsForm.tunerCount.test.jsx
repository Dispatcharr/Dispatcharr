import { fireEvent, render, screen } from '@testing-library/react';
import { MantineProvider } from '@mantine/core';
import { beforeEach, describe, expect, it } from 'vitest';
import StreamSettingsForm from '../StreamSettingsForm';
import useSettingsStore from '../../../../store/settings';
import { HDHR_TUNER_COUNT_MAX } from '../../../../utils/pages/SettingsUtils.js';

const renderForm = () =>
  render(
    <MantineProvider env="test">
      <StreamSettingsForm active />
    </MantineProvider>
  );

const tunerCountInput = () => screen.getByLabelText('HDHR Tuner Count');

const stepTunerCount = (direction) => {
  const control = tunerCountInput()
    .closest('.mantine-NumberInput-root')
    ?.querySelector(`[data-direction="${direction}"]`);
  fireEvent.pointerDown(control);
};

describe('HDHR Tuner Count stepper', () => {
  beforeEach(() => {
    useSettingsStore.setState({ settings: {} });
  });

  it('stays on Auto when stepping down via button or ArrowDown', () => {
    renderForm();
    const input = tunerCountInput();
    const root = input.closest('.mantine-NumberInput-root');

    expect(input).toHaveValue('');
    expect(root).toHaveClass('number-input-down-disabled');

    stepTunerCount('down');
    expect(input).toHaveValue('');
    expect(root).toHaveClass('number-input-down-disabled');

    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(input).toHaveValue('');
  });

  it('steps up from Auto to 1 and back down to Auto via buttons and arrow keys', () => {
    renderForm();
    const input = tunerCountInput();
    const root = input.closest('.mantine-NumberInput-root');

    expect(input).toHaveValue('');
    expect(root).toHaveClass('number-input-down-disabled');

    stepTunerCount('up');
    expect(input).toHaveValue('1');
    expect(root).not.toHaveClass('number-input-down-disabled');

    stepTunerCount('up');
    expect(input).toHaveValue('2');

    stepTunerCount('down');
    expect(input).toHaveValue('1');

    stepTunerCount('down');
    expect(input).toHaveValue('');
    expect(root).toHaveClass('number-input-down-disabled');

    // Pressing down again at Auto must not jump back to 1.
    stepTunerCount('down');
    expect(input).toHaveValue('');

    fireEvent.keyDown(input, { key: 'ArrowUp' });
    expect(input).toHaveValue('1');

    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(input).toHaveValue('');

    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(input).toHaveValue('');
  });

  it('shows a non-positive stored value as Auto', () => {
    useSettingsStore.setState({
      settings: {
        stream_settings: { value: { hdhr_tuner_count: -5 } },
      },
    });

    renderForm();

    expect(tunerCountInput()).toHaveValue('');
  });

  it('keeps the Auto placeholder when typing 0 on Auto, and clears when typing 0 over a number', () => {
    renderForm();
    const input = tunerCountInput();

    fireEvent.change(input, { target: { value: '0' } });
    expect(input).toHaveValue('');

    fireEvent.change(input, { target: { value: '10' } });
    expect(input).toHaveValue('10');

    fireEvent.change(input, { target: { value: '0' } });
    expect(input).toHaveValue('');
  });

  it('rejects values above the upper bound', () => {
    renderForm();
    const input = tunerCountInput();

    fireEvent.change(input, {
      target: { value: String(HDHR_TUNER_COUNT_MAX) },
    });
    expect(input).toHaveValue(String(HDHR_TUNER_COUNT_MAX));

    fireEvent.change(input, {
      target: { value: String(HDHR_TUNER_COUNT_MAX + 1) },
    });
    expect(input).toHaveValue(String(HDHR_TUNER_COUNT_MAX));
  });
});

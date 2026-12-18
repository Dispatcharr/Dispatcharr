import useSettingsStore from '../../../store/settings.jsx';
import useWarningsStore from '../../../store/warnings.jsx';
import useUserAgentsStore from '../../../store/userAgents.jsx';
import useStreamProfilesStore from '../../../store/streamProfiles.jsx';
import useOutputProfilesStore from '../../../store/outputProfiles.jsx';
import React, { useEffect, useState } from 'react';
import {
  HDHR_TUNER_COUNT_MAX,
  getChangedGroupSettings,
  parseGroupSettings,
  rehashStreams,
  saveGroupSettings,
} from '../../../utils/pages/SettingsUtils.js';
import useSettingsSaveGuard from '../../../hooks/useSettingsSaveGuard.jsx';
import {
  Alert,
  Button,
  Flex,
  MultiSelect,
  NumberInput,
  Select,
} from '@mantine/core';
import ConfirmationDialog from '../../ConfirmationDialog.jsx';
import { useForm } from '@mantine/form';
import {
  getStreamSettingsFormInitialValues,
  getStreamSettingsFormValidation,
} from '../../../utils/forms/settings/StreamSettingsFormUtils.js';
import { M3U_HASH_KEY_OPTIONS } from '../../../utils/m3uHashKey.js';
import { OUTPUT_FORMAT_OPTIONS } from '../../../constants.js';

const STREAM_GROUP = 'stream_settings';

const StreamSettingsForm = React.memo(({ active }) => {
  const settings = useSettingsStore((s) => s.settings);
  const suppressWarning = useWarningsStore((s) => s.suppressWarning);
  const isWarningSuppressed = useWarningsStore((s) => s.isWarningSuppressed);
  const userAgents = useUserAgentsStore((s) => s.userAgents);
  const streamProfiles = useStreamProfilesStore((s) => s.profiles);
  const outputProfiles = useOutputProfilesStore((s) => s.profiles);

  // Store pending changed settings when showing the dialog
  const [pendingChangedSettings, setPendingChangedSettings] = useState(null);

  const [saved, setSaved] = useState(false);
  const [rehashingStreams, setRehashingStreams] = useState(false);
  const [rehashSuccess, setRehashSuccess] = useState(false);
  const [rehashConfirmOpen, setRehashConfirmOpen] = useState(false);

  // Add a new state to track the dialog type
  const [rehashDialogType, setRehashDialogType] = useState(null); // 'save' or 'rehash'
  const { isSavingRef, runSave } = useSettingsSaveGuard();

  const form = useForm({
    mode: 'controlled',
    initialValues: getStreamSettingsFormInitialValues(),
    validate: getStreamSettingsFormValidation(),
  });

  useEffect(() => {
    if (!active) {
      setSaved(false);
      setRehashSuccess(false);
    }
  }, [active]);

  useEffect(() => {
    if (settings && !isSavingRef.current) {
      form.setValues(parseGroupSettings(settings, STREAM_GROUP));
    }
  }, [settings]);

  const executeSettingsSaveAndRehash = async () => {
    setRehashConfirmOpen(false);
    setSaved(false);

    // Use the stored pending values that were captured before the dialog was shown
    const changedSettings = pendingChangedSettings || {};

    try {
      await runSave(async () => {
        await saveGroupSettings(settings, STREAM_GROUP, changedSettings);
        setPendingChangedSettings(null);
        const latestSettings = useSettingsStore.getState().settings;
        if (latestSettings) {
          form.setValues(parseGroupSettings(latestSettings, STREAM_GROUP));
        }
        setSaved(true);
      });
    } catch (error) {
      // Error notifications are already shown by API functions
      // Just don't show the success message
      console.error('Error saving settings:', error);
      setPendingChangedSettings(null);
    }
  };

  const executeRehashStreamsOnly = async () => {
    setRehashingStreams(true);
    setRehashSuccess(false);
    setRehashConfirmOpen(false);

    try {
      await rehashStreams();
      setRehashSuccess(true);
      setTimeout(() => setRehashSuccess(false), 5000);
    } catch (error) {
      console.error('Error rehashing streams:', error);
    } finally {
      setRehashingStreams(false);
    }
  };

  const onRehashStreams = async () => {
    // Skip warning if it's been suppressed
    if (isWarningSuppressed('rehash-streams')) {
      return executeRehashStreamsOnly();
    }

    setRehashDialogType('rehash'); // Set dialog type to rehash
    setRehashConfirmOpen(true);
  };

  const handleRehashConfirm = () => {
    if (rehashDialogType === 'save') {
      executeSettingsSaveAndRehash();
    } else {
      executeRehashStreamsOnly();
    }
  };

  const onSubmit = async () => {
    setSaved(false);

    const values = form.getValues();
    const changedSettings = getChangedGroupSettings(
      values,
      settings,
      STREAM_GROUP
    );

    // Check if m3u_hash_key changed from the grouped stream_settings
    const currentHashKey =
      settings['stream_settings']?.value?.m3u_hash_key || '';
    const newHashKey = values['m3u_hash_key']?.join(',') || '';
    const m3uHashKeyChanged = currentHashKey !== newHashKey;

    // If M3U hash key changed, show warning (unless suppressed)
    if (m3uHashKeyChanged && !isWarningSuppressed('rehash-streams')) {
      // Store the changed settings before showing dialog
      setPendingChangedSettings(changedSettings);
      setRehashDialogType('save'); // Set dialog type to save
      setRehashConfirmOpen(true);
      return;
    }

    try {
      await runSave(async () => {
        await saveGroupSettings(settings, STREAM_GROUP, changedSettings);
        const latestSettings = useSettingsStore.getState().settings;
        if (latestSettings) {
          form.setValues(parseGroupSettings(latestSettings, STREAM_GROUP));
        }
        setSaved(true);
      });
    } catch (error) {
      // Error notifications are already shown by API functions
      // Just don't show the success message
      console.error('Error saving settings:', error);
    }
  };

  const hdhrTunerCount = Number(form.values['hdhr_tuner_count']);
  const isTunerCountAuto = !(hdhrTunerCount > 0);

  return (
    <>
      <form onSubmit={form.onSubmit(onSubmit)}>
        {saved && (
          <Alert variant="light" color="green" title="Saved Successfully" />
        )}
        <Select
          searchable
          {...form.getInputProps('default_user_agent')}
          id="default_user_agent"
          name="default_user_agent"
          label="Default User Agent"
          description="User agent string sent when fetching streams. Some providers require a specific value to serve content."
          data={userAgents.map((option) => ({
            value: `${option.id}`,
            label: option.name,
          }))}
        />
        <Select
          searchable
          {...form.getInputProps('default_stream_profile')}
          id="default_stream_profile"
          name="default_stream_profile"
          label="Default Stream Profile"
          description="Used when a channel has no profile. Live and catchup use the channel's effective profile; Redirect here also applies to VOD."
          data={streamProfiles.map((option) => ({
            value: `${option.id}`,
            label: option.name,
          }))}
        />
        <Select
          {...form.getInputProps('default_output_format')}
          id="default_output_format"
          name="default_output_format"
          label="Default Output Format"
          description="Container format used when proxying streams. MPEG-TS is broadly compatible with media players and devices; fMP4 has better support for modern codecs like AV1 and is preferred by some newer clients; HLS serves a segmented playlist for native Apple players and web playback."
          data={OUTPUT_FORMAT_OPTIONS}
        />
        <Select
          label="HDHR Default Output Profile"
          description="Output profile applied to all HDHR stream URLs when no profile is specified in the URL path."
          clearable
          searchable
          placeholder="No transcoding (pass-through)"
          value={
            form.values['hdhr_output_profile_id'] != null
              ? `${form.values['hdhr_output_profile_id']}`
              : null
          }
          onChange={(value) =>
            form.setFieldValue(
              'hdhr_output_profile_id',
              value ? parseInt(value, 10) : null
            )
          }
          data={outputProfiles
            .filter((p) => p.is_active)
            .map((p) => ({ value: `${p.id}`, label: p.name }))}
        />
        <Select
          {...form.getInputProps('hdhr_output_format')}
          id="hdhr_output_format"
          name="hdhr_output_format"
          label="HDHR Default Output Format"
          description="Override Default Output Format for HDHR stream URLs. Most HDHR clients expect MPEG-TS."
          data={[
            { value: 'system', label: 'System Default' },
            ...OUTPUT_FORMAT_OPTIONS,
          ]}
        />
        <NumberInput
          id="hdhr_tuner_count"
          name="hdhr_tuner_count"
          label="HDHR Tuner Count"
          description="Tuner count reported to HDHR clients in discover.json. Auto calculates it from your M3U profiles and custom streams. This does not limit actual connections."
          placeholder="Auto"
          min={0}
          max={HDHR_TUNER_COUNT_MAX}
          // Empty means Auto (stored as 0). Mantine steps an empty field
          // from startValue in both directions, so startValue={1} lets
          // stepping up leave Auto while onValueChange ignores decrement
          // when the field is already Auto.
          startValue={1}
          allowDecimal={false}
          allowNegative={false}
          isAllowed={({ floatValue }) => {
            if (floatValue === undefined) {
              return true;
            }
            if (isTunerCountAuto && floatValue === 0) {
              return false;
            }
            return floatValue <= HDHR_TUNER_COUNT_MAX;
          }}
          className={
            isTunerCountAuto ? 'number-input-down-disabled' : undefined
          }
          // Non-positive values are Auto and shown as an empty field.
          value={isTunerCountAuto ? '' : form.values['hdhr_tuner_count']}
          onValueChange={({ floatValue }, { source }) => {
            if (source === 'prop') {
              return;
            }
            if (source === 'decrement' && isTunerCountAuto) {
              return;
            }
            const next = Number(floatValue);
            form.setFieldValue(
              'hdhr_tuner_count',
              Number.isFinite(next) && next > 0
                ? Math.min(Math.trunc(next), HDHR_TUNER_COUNT_MAX)
                : 0
            );
          }}
        />

        <MultiSelect
          id="m3u_hash_key"
          name="m3u_hash_key"
          label="M3U Hash Key"
          description="Fields used to generate a stable identifier for each stream. Changing this requires rehashing all streams."
          data={M3U_HASH_KEY_OPTIONS}
          {...form.getInputProps('m3u_hash_key')}
        />

        {rehashSuccess && (
          <Alert
            variant="light"
            color="green"
            title="Rehash task queued successfully"
          />
        )}

        <Flex mih={50} gap="xs" justify="space-between" align="flex-end">
          <Button
            onClick={onRehashStreams}
            loading={rehashingStreams}
            variant="outline"
            color="blue"
          >
            Rehash Streams
          </Button>
          <Button type="submit" disabled={form.submitting} variant="default">
            Save
          </Button>
        </Flex>
      </form>

      <ConfirmationDialog
        opened={rehashConfirmOpen}
        onClose={() => {
          setRehashConfirmOpen(false);
          setRehashDialogType(null);
          // Clear pending values when dialog is cancelled
          setPendingChangedSettings(null);
        }}
        onConfirm={handleRehashConfirm}
        title={
          rehashDialogType === 'save'
            ? 'Save Settings and Rehash Streams'
            : 'Confirm Stream Rehash'
        }
        message={
          <div style={{ whiteSpace: 'pre-line' }}>
            {`Are you sure you want to rehash all streams?

This process may take a while depending on the number of streams.
Do not shut down Dispatcharr until the rehashing is complete.
M3U refreshes will be blocked until this process finishes.

Please ensure you have time to let this complete before proceeding.`}
          </div>
        }
        confirmLabel={
          rehashDialogType === 'save' ? 'Save and Rehash' : 'Start Rehash'
        }
        cancelLabel="Cancel"
        actionKey="rehash-streams"
        onSuppressChange={suppressWarning}
        size="md"
      />
    </>
  );
});

export default StreamSettingsForm;

import { useState } from 'react';
import { Stack, Switch, Text } from '@mantine/core';
import ConfirmationDialog from '../../ConfirmationDialog.jsx';
import useSettingsStore from '../../../store/settings.jsx';
import useStreamProfilesStore from '../../../store/streamProfiles.jsx';
import { parseGroupSettings, saveGroupSettings } from '../../../utils/pages/SettingsUtils.js';

const STREAM_GROUP = 'stream_settings';

export default function DrmSettingsForm() {
  const settings = useSettingsStore((state) => state.settings);
  const profiles = useStreamProfilesStore((state) => state.profiles);
  const [saving, setSaving] = useState(false);
  const [confirmEnable, setConfirmEnable] = useState(false);
  const values = parseGroupSettings(settings, STREAM_GROUP);
  const profile = profiles.find(
    ({ id }) => String(id) === String(values.default_stream_profile)
  );
  const supported = profile?.locked && ['Proxy', 'Redirect'].includes(profile.name);

  const updatePassthrough = async (enabled) => {
    setSaving(true);
    try {
      await saveGroupSettings(settings, STREAM_GROUP, { drm_passthrough: enabled });
    } catch {
      // The settings API displays the error notification.
    } finally {
      setSaving(false);
    }
  };

  return (
    <Stack>
      <Text>DRM Passthrough works only in Proxy and Redirect modes.</Text>
      <Switch
        label="Enable DRM Passthrough"
        description="If you enable DRM Passthrough, Proxy mode exposes the original streaming URL to the player. This URL may contain provider credentials."
        checked={Boolean(supported && values.drm_passthrough)}
        disabled={!supported || saving}
        onChange={(event) => {
          if (event.currentTarget.checked) {
            setConfirmEnable(true);
          } else {
            updatePassthrough(false);
          }
        }}
      />
      <ConfirmationDialog
        opened={confirmEnable && Boolean(supported)}
        onClose={() => setConfirmEnable(false)}
        onConfirm={() => {
          setConfirmEnable(false);
          updatePassthrough(true);
        }}
        title="Enable DRM Passthrough?"
        message="Enabling DRM Passthrough exposes the original streaming URL to the player. This URL may contain provider credentials."
        confirmLabel="Enable DRM Passthrough"
      />
    </Stack>
  );
}

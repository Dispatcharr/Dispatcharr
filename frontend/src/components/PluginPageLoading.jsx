import { Center, Loader, Stack, Text } from '@mantine/core';

export default function PluginPageLoading() {
  return <Center mih={280} role="status" aria-live="polite">
    <Stack align="center" gap="sm">
      <Loader size="sm" />
      <Text size="sm" c="dimmed">Loading Page…</Text>
    </Stack>
  </Center>;
}

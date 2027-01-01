// Modal.js
import React from 'react';
import { Alert, Button, Flex, Modal, TextInput } from '@mantine/core';
import { isNotEmpty, useForm } from '@mantine/form';
import useChannelsStore from '../../store/channels';
import { showNotification } from '../../utils/notificationUtils.js';
import {
  addChannelGroup,
  updateChannelGroup,
} from '../../utils/forms/ChannelGroupUtils.js';

const ChannelGroup = ({
  channelGroup = null,
  isOpen,
  onClose,
  onExitTransitionEnd,
}) => {
  const canEditChannelGroup = useChannelsStore((s) => s.canEditChannelGroup);

  // Check if editing is allowed
  const canEdit = !channelGroup || canEditChannelGroup(channelGroup.id);

  const form = useForm({
    mode: 'uncontrolled',
    initialValues: {
      name: channelGroup ? channelGroup.name : '',
    },

    validate: {
      name: isNotEmpty('Specify a name'),
    },
  });

  const onSubmit = async () => {
    // Prevent submission if editing is not allowed
    if (channelGroup && !canEdit) {
      showNotification({
        title: 'Error',
        message: 'Cannot edit group with M3U account associations',
        color: 'red',
      });
      return;
    }

    const values = form.getValues();
    const newGroup = channelGroup
      ? await updateChannelGroup(channelGroup, values)
      : await addChannelGroup(values);

    form.reset();
    onClose(newGroup); // Pass the new/updated group back to parent
  };

  return (
    <Modal
      opened={isOpen}
      onClose={onClose}
      onExitTransitionEnd={onExitTransitionEnd}
      title="Channel Group"
      zIndex={300}
    >
      {channelGroup && !canEdit && (
        <Alert color="yellow" mb="md">
          This group cannot be edited because it has M3U account associations.
        </Alert>
      )}
      <form onSubmit={form.onSubmit(onSubmit)}>
        <TextInput
          name="name"
          label="Name"
          disabled={channelGroup && !canEdit}
          {...form.getInputProps('name')}
          key={form.key('name')}
        />

        <Flex mih={50} gap="xs" justify="flex-end" align="flex-end">
          <Button
            type="submit"
            variant="contained"
            color="primary"
            disabled={form.submitting || (channelGroup && !canEdit)}
            size="small"
          >
            Submit
          </Button>
        </Flex>
      </form>
    </Modal>
  );
};

export default ChannelGroup;

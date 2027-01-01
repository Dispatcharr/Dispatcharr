import { Modal } from '@mantine/core';
import { useState } from 'react';
import ServerGroupsTable from './tables/ServerGroupsTable';

const ServerGroupsManagerModal = ({
  isOpen,
  onClose,
  onGroupCreated,
  openCreateOnMount = false,
}) => {
  const [childOpen, setChildOpen] = useState(false);
  return (
    <Modal
      opened={isOpen}
      onClose={onClose}
      title="Server Groups"
      size="md"
      centered
      closeOnEscape={!childOpen}
      closeOnClickOutside={!childOpen}
      trapFocus={!childOpen}
    >
      {isOpen ? (
        <ServerGroupsTable
          onGroupCreated={onGroupCreated}
          openCreateOnMount={openCreateOnMount}
          onOverlayChange={setChildOpen}
        />
      ) : null}
    </Modal>
  );
};

export default ServerGroupsManagerModal;

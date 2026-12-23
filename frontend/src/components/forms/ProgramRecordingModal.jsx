import React, { useState } from 'react';
import { Modal, Flex, Button, Anchor } from '@mantine/core';
import { deleteRecordingById } from '../../utils/cards/RecordingCardUtils.js';
import { deleteSeriesAndRule } from '../../utils/cards/RecordingCardUtils.js';
import { deleteSeriesRuleByTvgId } from '../../utils/guideUtils.js';
import SeriesRuleEditorModal from './SeriesRuleEditorModal.jsx';

// Whether the recorded listing is mostly in the same time slot as this program,
// as it is when an EPG refresh only moved it a little.
const isSameSlot = (recorded, recording, program) => {
  const start = Date.parse(program.start_time);
  const end = Date.parse(program.end_time);
  const overlap =
    Math.min(Date.parse(recorded.end_time ?? recording.end_time), end) -
    Math.max(Date.parse(recorded.start_time ?? recording.start_time), start);
  return overlap > (end - start) / 2;
};

export default function ProgramRecordingModal({
  opened,
  onClose,
  program,
  recording,
  existingRuleMode,
  existingRule,
  epgSourceId,
  onRecordOne,
  onRecordSeriesAll,
  onRecordSeriesNew,
  onExistingRuleModeChange,
  allowSeries = true,
}) {
  const [editorOpen, setEditorOpen] = useState(false);

  // Delete has to key off the source stored on the rule, not the source of the
  // channel that was clicked: sending a source for an unsourced rule would
  // match nothing and delete it.
  const ruleSourceId = existingRule?.epg_source_id || undefined;

  // The recording may only overlap this program: a recurring or manual block,
  // or the recording of a neighbor that was extended or whose listing moved.
  const recorded = recording?.custom_properties?.program;
  const isSameId = recorded?.id != null && recorded.id === program?.id;
  // Series removal acts on this program's title, so it needs a recording of
  // this program or series.
  const isSameSeries =
    isSameId ||
    (recorded?.tvg_id != null &&
      recorded.tvg_id === program?.tvg_id &&
      recorded.title != null &&
      recorded.title === program?.title);
  // Name the recording when it is not the one for this airing, so the wrong
  // one is not removed by mistake.
  let removeLabel = 'Remove this recording';
  if (!isSameSeries && recorded?.title) {
    removeLabel = `Remove recording "${recorded.title}"`;
  } else if (
    isSameSeries &&
    !isSameId &&
    !isSameSlot(recorded, recording, program)
  ) {
    removeLabel = 'Remove recording of another airing';
  }

  const handleRemoveRecording = async () => {
    try {
      await deleteRecordingById(recording.id);
    } catch (error) {
      console.warn('Failed to delete recording', error);
    }
    // recording_cancelled WS event triggers the debounced fetchRecordings()
    onClose();
  };

  const handleRemoveSeries = async () => {
    await deleteSeriesAndRule({
      tvg_id: program.tvg_id,
      title: program.title,
      epg_source_id: ruleSourceId,
    });
    // recordings_refreshed WS event triggers the debounced fetchRecordings()
    onClose();
  };

  const handleRemoveSeriesRule = async () => {
    await deleteSeriesRuleByTvgId(program.tvg_id, program.title, ruleSourceId);
    onExistingRuleModeChange(null);
    onClose();
  };

  return (
    <Modal
      opened={opened}
      onClose={onClose}
      title={`Record: ${program?.title}`}
      centered
      radius="md"
      zIndex={9999}
      overlayProps={{ color: '#000', backgroundOpacity: 0.55, blur: 0 }}
      styles={{
        content: { backgroundColor: '#18181B', color: 'white' },
        header: { backgroundColor: '#18181B', color: 'white' },
        title: { color: 'white' },
      }}
    >
      <Flex direction="column" gap="sm">
        <Button
          onClick={() => {
            onRecordOne();
            onClose();
          }}
        >
          Just this one
        </Button>

        {allowSeries && (
          <>
            <Button
              variant="light"
              onClick={() => {
                onRecordSeriesAll();
                onClose();
              }}
            >
              Every episode
            </Button>

            <Button
              variant="light"
              onClick={() => {
                onRecordSeriesNew();
                onClose();
              }}
            >
              New episodes only
            </Button>

            <Anchor
              component="button"
              type="button"
              size="xs"
              ta="center"
              onClick={() => setEditorOpen(true)}
            >
              Customize rule...
            </Anchor>
          </>
        )}

        {recording && (
          <>
            <Button
              color="orange"
              variant="light"
              onClick={handleRemoveRecording}
            >
              {removeLabel}
            </Button>
            {allowSeries && isSameSeries && (
              <Button color="red" variant="light" onClick={handleRemoveSeries}>
                Remove this series (scheduled)
              </Button>
            )}
          </>
        )}

        {allowSeries && existingRuleMode && (
          <Button color="red" variant="subtle" onClick={handleRemoveSeriesRule}>
            Remove series rule ({existingRuleMode})
          </Button>
        )}
      </Flex>

      {allowSeries && (
        <SeriesRuleEditorModal
          opened={editorOpen}
          onClose={() => setEditorOpen(false)}
          initialRule={
            existingRule
              ? {
                  ...existingRule,
                  ...(epgSourceId &&
                  (existingRule.epg_source_id == null ||
                    existingRule.epg_source_id === '')
                    ? { epg_source_id: epgSourceId }
                    : {}),
                }
              : program
                ? {
                    tvg_id: program.tvg_id,
                    title: program.title,
                    title_mode: 'exact',
                    mode: 'all',
                    ...(epgSourceId ? { epg_source_id: epgSourceId } : {}),
                  }
                : null
          }
          onSaved={() => {
            onClose();
          }}
        />
      )}
    </Modal>
  );
}

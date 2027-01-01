import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import ChannelsTable from '../components/tables/ChannelsTable';
import StreamsTable from '../components/tables/StreamsTable';
import { Box, Button, Tabs, Tooltip } from '@mantine/core';
import { PanelRightClose, PanelRightOpen } from 'lucide-react';
import { Allotment } from 'allotment';
import { USER_LEVELS } from '../constants';
import useAuthStore from '../store/auth';
import useLogosStore from '../store/logos';
import useBrowserStorage from '../hooks/useBrowserStorage';
import ErrorBoundary from '../components/ErrorBoundary';
import './channels.css';

const PageContent = () => {
  const authUser = useAuthStore((s) => s.user);
  const fetchChannelAssignableLogos = useLogosStore(
    (s) => s.fetchChannelAssignableLogos
  );
  const enableLogoRendering = useLogosStore((s) => s.enableLogoRendering);

  const channelsReady = useRef(false);
  const streamsReady = useRef(false);
  const logosTriggered = useRef(false);
  const workspaceRef = useRef(null);
  const splitRef = useRef(null);
  const streamsPaneRef = useRef(null);
  const [narrow, setNarrow] = useState(
    () => typeof window !== 'undefined' && window.innerWidth < 1000
  );
  const [workspaceWidth, setWorkspaceWidth] = useState(0);
  const [activePane, setActivePane] = useState('channels');
  const [streamsCollapsed, setStreamsCollapsed] = useBrowserStorage(
    'channels-workspace-streams-collapsed',
    false,
    { storage: 'session' }
  );
  const authId = authUser?.id;
  const hasStreamsPane = authUser?.user_level > USER_LEVELS.STANDARD;

  const [storedAllotmentSizes, setAllotmentSizes] = useBrowserStorage(
    'channels-splitter-sizes',
    [60, 40]
  );
  const allotmentSizes =
    Array.isArray(storedAllotmentSizes) &&
    storedAllotmentSizes.length === 2 &&
    storedAllotmentSizes.every((size) => Number.isFinite(size) && size > 0)
      ? storedAllotmentSizes
      : [60, 40];

  // Only load logos when BOTH tables are ready
  const tryLoadLogos = useCallback(() => {
    if (
      channelsReady.current &&
      (streamsReady.current || !hasStreamsPane) &&
      !logosTriggered.current
    ) {
      logosTriggered.current = true;
      // Use requestAnimationFrame to defer logo loading until after browser paint
      // This ensures EPG column is fully rendered before logos start loading
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          enableLogoRendering();
          fetchChannelAssignableLogos();
        });
      });
    }
  }, [fetchChannelAssignableLogos, enableLogoRendering, hasStreamsPane]);

  const handleChannelsReady = useCallback(() => {
    channelsReady.current = true;
    tryLoadLogos();
  }, [tryLoadLogos]);

  const handleStreamsReady = useCallback(() => {
    streamsReady.current = true;
    tryLoadLogos();
  }, [tryLoadLogos]);

  useEffect(() => {
    tryLoadLogos();
  }, [tryLoadLogos]);

  useLayoutEffect(() => {
    const workspace = workspaceRef.current;
    if (!workspace) return;
    const updateLayout = (width) => {
      if (width <= 0) return;
      if (
        width < 1000 &&
        streamsPaneRef.current?.contains(document.activeElement)
      ) {
        setActivePane('streams');
      }
      setNarrow(width < 1000);
      setWorkspaceWidth(width);
    };
    updateLayout(workspace.getBoundingClientRect().width);
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(([entry]) => {
      updateLayout(entry.contentRect.width);
    });
    observer.observe(workspace);
    return () => observer.disconnect();
  }, [authId]);

  // Visibility changes must not replace the saved desktop split with a full pane.
  useEffect(() => {
    if (narrow || streamsCollapsed || !hasStreamsPane) return;
    const frame = requestAnimationFrame(() => {
      const width = workspaceRef.current?.clientWidth ?? 0;
      const total = allotmentSizes.reduce((sum, size) => sum + size, 0);
      if (width && total > 0) {
        splitRef.current?.resize(
          allotmentSizes.map((size) => (width * size) / total)
        );
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [
    narrow,
    streamsCollapsed,
    hasStreamsPane,
    allotmentSizes,
    workspaceWidth,
  ]);

  const openStreams = useCallback(() => {
    setActivePane('streams');
    if (!narrow) setStreamsCollapsed(false);
  }, [narrow, setStreamsCollapsed]);

  if (!authId) return <></>;

  if (!hasStreamsPane) {
    return (
      <Box
        ref={workspaceRef}
        className="channels-workspace channels-workspace-single"
      >
        <ChannelsTable onReady={handleChannelsReady} />
      </Box>
    );
  }

  return (
    <Box
      ref={workspaceRef}
      className="channels-workspace"
      data-narrow={narrow || undefined}
      data-streams-collapsed={(!narrow && streamsCollapsed) || undefined}
    >
      {narrow && (
        <Tabs
          color="#14917E"
          className="workspace-navigation"
          value={activePane}
          onChange={(pane) => {
            if (pane === 'streams') openStreams();
            else setActivePane('channels');
          }}
        >
          <Tabs.List grow aria-label="Channel workspace">
            <Tabs.Tab value="channels" aria-controls="channels-workspace-pane">
              Channels
            </Tabs.Tab>
            <Tabs.Tab value="streams" aria-controls="streams-workspace-pane">
              Streams
            </Tabs.Tab>
          </Tabs.List>
        </Tabs>
      )}
      <Box className="workspace-split">
        <Allotment
          ref={splitRef}
          defaultSizes={allotmentSizes}
          className="custom-allotment"
          minSize={narrow ? 0 : 300}
          separator={!narrow && !streamsCollapsed}
          onDragEnd={(sizes) => {
            if (
              !narrow &&
              !streamsCollapsed &&
              sizes.every((size) => size > 0)
            ) {
              setAllotmentSizes(sizes);
            }
          }}
        >
          <Allotment.Pane visible={!narrow || activePane === 'channels'}>
            <Box
              className="workspace-pane"
              id="channels-workspace-pane"
              role={narrow ? 'tabpanel' : undefined}
              aria-label="Channels"
              hidden={narrow && activePane !== 'channels'}
              inert={narrow && activePane !== 'channels' ? true : undefined}
            >
              <ChannelsTable
                onReady={handleChannelsReady}
                onOpenStreams={openStreams}
              />
            </Box>
          </Allotment.Pane>
          <Allotment.Pane
            visible={narrow ? activePane === 'streams' : !streamsCollapsed}
          >
            <Box
              ref={streamsPaneRef}
              className="workspace-pane"
              id="streams-workspace-pane"
              role={narrow ? 'tabpanel' : undefined}
              aria-label="Streams"
              hidden={narrow ? activePane !== 'streams' : streamsCollapsed}
              inert={
                (narrow ? activePane !== 'streams' : streamsCollapsed)
                  ? true
                  : undefined
              }
            >
              <StreamsTable onReady={handleStreamsReady} />
            </Box>
          </Allotment.Pane>
        </Allotment>
        {!narrow && !streamsCollapsed && (
          <div
            role="separator"
            tabIndex={0}
            aria-label="Resize Channels and Streams panes"
            aria-orientation="vertical"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(
              (100 * allotmentSizes[0]) /
                allotmentSizes.reduce((a, b) => a + b, 0)
            )}
            className="workspace-keyboard-sash"
            style={{
              left: `${(100 * allotmentSizes[0]) / allotmentSizes.reduce((a, b) => a + b, 0)}%`,
            }}
            onKeyDown={(event) => {
              if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
              event.preventDefault();
              const width = workspaceRef.current?.clientWidth || 1000;
              const total = allotmentSizes.reduce((a, b) => a + b, 0);
              const current = (width * allotmentSizes[0]) / total;
              const next = Math.max(
                300,
                Math.min(
                  width - 300,
                  current +
                    (event.key === 'ArrowRight' ? 1 : -1) *
                      (event.shiftKey ? 50 : 10)
                )
              );
              setAllotmentSizes([next, width - next]);
            }}
          />
        )}
      </Box>
      {!narrow && (
        <Tooltip
          label={streamsCollapsed ? 'Restore Streams' : 'Collapse Streams'}
          disabled={streamsCollapsed}
        >
          <Button
            className="workspace-collapse"
            variant={streamsCollapsed ? 'default' : 'transparent'}
            color="gray"
            size="compact-xs"
            aria-label={
              streamsCollapsed ? 'Restore Streams' : 'Collapse Streams'
            }
            aria-expanded={!streamsCollapsed}
            onClick={() => setStreamsCollapsed((value) => !value)}
          >
            {streamsCollapsed ? (
              <>
                <PanelRightOpen size={18} />
                Restore Streams
              </>
            ) : (
              <PanelRightClose size={18} />
            )}
          </Button>
        </Tooltip>
      )}
    </Box>
  );
};

const ChannelsPage = () => {
  return (
    <ErrorBoundary inline>
      <PageContent />
    </ErrorBoundary>
  );
};

export default ChannelsPage;

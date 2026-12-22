import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { renderToStaticMarkup } from 'react-dom/server';
import RecordingIndicator from '../RecordingIndicator';

describe('RecordingIndicator', () => {
  const indicator = (props) => {
    render(<RecordingIndicator {...props} />);
    return screen.getByRole('img');
  };

  it('is a solid circle when the whole program records', () => {
    const circle = indicator({ coverage: 1 });

    expect(circle).toHaveAttribute('aria-label', 'Set to record');
    expect(circle).toHaveAttribute('title', 'Set to record');
    expect(circle.style.backgroundColor).toBe('red');
  });

  it('states how much of the program records when partial', () => {
    const circle = indicator({ coverage: 0.5 });

    expect(circle).toHaveAttribute('aria-label', 'Partially set to record');
    expect(circle).toHaveAttribute('title', 'Partially set to record (50%)');
    expect(circle.style.backgroundColor).toBe('transparent');
  });

  // The test DOM drops gradient styles, so read them from the markup.
  const markup = (coverage) =>
    renderToStaticMarkup(<RecordingIndicator coverage={coverage} />);

  it('fills a partial circle by the share that records', () => {
    expect(markup(0.5)).toContain('conic-gradient(red 50%');
  });

  it('never looks or reads complete while partial', () => {
    expect(markup(0.999)).toContain('conic-gradient(red 85%');
    expect(
      indicator({ coverage: 0.999, labelSuffix: ' here' })
    ).toHaveAttribute('title', 'Partially set to record here (99%)');
  });

  it('never looks or reads empty while partial', () => {
    expect(markup(0.001)).toContain('conic-gradient(red 15%');
    expect(indicator({ coverage: 0.001 })).toHaveAttribute(
      'title',
      'Partially set to record (1%)'
    );
  });
});

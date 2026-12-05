import { area as computeArea, type Shape } from './shapes';
import { log } from '../util/logger.js';

export function report(shapes: Shape[]): number {
  const total = shapes.reduce((sum, shape) => sum + computeArea(shape), 0);
  log('total ' + total);
  return total;
}

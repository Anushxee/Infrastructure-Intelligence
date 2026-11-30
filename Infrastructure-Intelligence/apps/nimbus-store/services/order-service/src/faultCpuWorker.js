'use strict';
// Deliberately CPU-bound worker; the parent always terminates it at the configured hard deadline.
let value = 0x12345678;
for (;;) {
  value = (Math.imul(value, 1664525) + 1013904223) | 0;
}

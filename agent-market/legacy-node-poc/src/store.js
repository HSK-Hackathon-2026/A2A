'use strict';
// Minimal JSON-file persistence for the PoC (swap for a database in production).
const fs = require('fs');
const path = require('path');

class JsonStore {
  constructor(file, defaults) {
    this.file = file;
    fs.mkdirSync(path.dirname(file), { recursive: true });
    let loaded = {};
    try { loaded = JSON.parse(fs.readFileSync(file, 'utf8')); } catch { /* fresh */ }
    this.data = { ...structuredClone(defaults), ...loaded };
    this.timer = null;
  }

  save() {
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.flush(), 150);
  }

  flush() {
    const tmp = `${this.file}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(this.data, null, 1));
    fs.renameSync(tmp, this.file);
  }

  event(type, detail) {
    if (!this.data.events) this.data.events = [];
    this.data.events.unshift({ at: new Date().toISOString(), type, ...detail });
    this.data.events.length = Math.min(this.data.events.length, 500);
    this.save();
  }
}

module.exports = { JsonStore };

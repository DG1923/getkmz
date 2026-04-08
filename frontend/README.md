# Angular frontend demo

This app uses Leaflet and only asks the backend for features inside the current viewport.

## Run

```bash
cd frontend
npm install
npm start
```

Backend should be running on `http://localhost:8000`.

## Why this frontend pattern helps

- avoids loading all 5,000 files in one request
- redraws only what is visible
- keeps metadata/detail loading separate from map rendering
- is easy to upgrade later to vector tiles

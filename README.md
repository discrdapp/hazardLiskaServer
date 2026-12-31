# HazardLiska
Virtual play balances only. Node serves the API and sockets. The Render build installs a private Python worker and downloads the unchanged [sroot/lgd-cards-gen3 model](https://huggingface.co/sroot/lgd-cards-gen3/tree/b2e9e89cc0138a70fc3ac5661922f99b4e3ae135) (AGPL-3.0) with SHA-256 verification. No local weights or captured examples are included.
Configure MONGO_URI, JWT_SECRET and a separate PostgreSQL DATABASE_URL. Run npm install and node server.js on one native Render instance. The worker applies Alembic migrations during startup.

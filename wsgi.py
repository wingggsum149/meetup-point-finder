"""WSGI entry point used by gunicorn in the container (Coolify)."""

from webapp import create_app

app = create_app()

if __name__ == "__main__":
    from webapp import main

    raise SystemExit(main())

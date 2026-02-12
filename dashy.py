from argparse import ArgumentParser, Namespace
import logging
import threading
from os import getenv
from pathlib import Path
from typing import Optional

import docker
import yaml

logger = logging.getLogger(__file__)
logging.basicConfig(
    format="%(asctime)s:%(levelname)s:%(message)s", datefmt="%Y-%m-%d %H:%M:%S"
)


def load_or_default(path: Path, default: dict):
    if path.is_file():
        logger.debug(f"Loading old config from {path}")
        with open(path, "r") as f:
            return yaml.safe_load(f)
    else:
        logger.debug(f"Path {path} doesn't exist")
        return default


def build_config(client: docker.DockerClient, args: Namespace):
    logger.info("Building configs")
    dashy_sections = dict()
    traefik_sections = dict()

    for c in client.containers.list():
        labels = c.labels
        has_dashy_label = any(k.startswith(args.label_prefix) for k in labels)
        has_traefik_label = labels.get("traefik.enable", False)
        if has_dashy_label or has_traefik_label:
            # transfer all keys starting with LABEL_PREFIX
            # TODO: transfer only valid keys?
            item = {
                k[len(args.label_prefix) :]: v
                for k, v in labels.items()
                if k.startswith(args.label_prefix)
            }
            # except "section", that's not a property of the item
            item.pop("section", None)

            # if title isn't specified, default to container name
            if "title" not in item:
                item["title"] = c.name

            # set URL from container name if not explicitly set and default_domain was given
            if args.default_domain and "url" not in item:
                item["url"] = f"https://{c.name}{args.default_domain}"

            # item to relevant sections
            section_name = labels.get(
                f"{args.label_prefix}section", args.default_category
            )
            if has_dashy_label:
                section = dashy_sections.setdefault(section_name, [])
                section.append(item)
                logger.debug(f"New discovery item: {item}")

            if has_traefik_label and not labels.get("dozzle.hidden", False):
                section = traefik_sections.setdefault(section_name, [])
                section.append(item)
                logger.debug(f"New traefik item: {item}")

    # load old configs (if they exist) and replace sections
    dashy_config = load_or_default(
        args.output_dir / "discovery.yml",
        dict(
            pageInfo=dict(
                title="Autodiscovery",
                description=f"All services with a label starting with {args.label_prefix}",
            )
        ),
    )
    dashy_config["sections"] = [
        dict(name=k, items=v) for k, v in dashy_sections.items()
    ]

    traefik_config = load_or_default(
        args.output_dir / "traefik.yml",
        dict(
            pageInfo=dict(
                title="Traefik", description="All services with traefik.enable = true"
            )
        ),
    )
    traefik_config["sections"] = [
        dict(name=k, items=v) for k, v in traefik_sections.items()
    ]

    # Write files
    with open(args.output_dir / "discovery.yml", "w") as f:
        yaml.dump(dashy_config, f)
        logger.info(f"Wrote discovery config to {f.name}")
    with open(args.output_dir / "traefik.yml", "w") as f:
        yaml.dump(traefik_config, f)
        logger.info(f"Wrote traefik config to {f.name}")


def daemon(client, args):
    debounce_timer: Optional[threading.Timer] = None

    logger.info("Starting daemon, generating configs.")
    build_config(client, args)
    logger.info("Listening for container events")
    for e in client.events(decode=True):
        if e["Type"] == "container" and e["Action"] in (
            "start",
            "stop",
            "die",
            "destroy",
        ):
            logger.debug(f"Received container {e["Action"]} event")
            if debounce_timer:
                logger.debug("Cancelling old debounce timer")
                debounce_timer.cancel()
            debounce_timer = threading.Timer(
                args.debounce, lambda: build_config(client, args)
            )
            debounce_timer.start()
            logger.debug(f"Starting debounce timer ({args.debounce}s)")

    logger.error("Lost connection to docker")
    exit(1)


if __name__ == "__main__":
    ap = ArgumentParser(
        prog="dashy-discovery.py",
        description="""
        Generates YAML configurations for Dashy from Docker labels: discovery.yml and traefik.yml.
        For discovery.yml, the labels are dashy.{name/icon/url/section}.
        For traefik.yml, all containers with traefik.enable=true are collected (unless they have dozzle.hidden=true),
        but the dashy labels still apply. CLI options can be set from environment variables.
        """,
    )

    ap.add_argument(
        "mode",
        choices=["daemon", "build"],
        help="Whether to build the configuration only once or every time a container starts/stops/dies/is destroyed",
    )
    ap.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path(getenv("OUTPUT_DIR", Path(__file__).parent)).absolute(),
        help="Path to the directory where the .yml files will be placed",
    )
    ap.add_argument(
        "-d",
        "--default-domain",
        type=str,
        default=getenv("DEFAULT_DOMAIN"),
        help="If specified, sets URL to {CONTAINER_NAME}{DEFAULT_DOMAIN}. If omitted, entries are only generated if dashy.url is set.",
    )
    ap.add_argument(
        "-c",
        "--default-category",
        type=str,
        default=getenv("DEFAULT_CATEGORY", "No Category"),
        help="Name of the default category, if no section is specified. Defaults to 'No Category'.",
    )
    ap.add_argument(
        "-l",
        "--label-prefix",
        type=str,
        default=getenv("LABEL_PREFIX", "dashy."),
        help="The prefix of the docker labels. Stripped before transfer to the config. Defaults to 'dashy.'. Label 'dashy.icon=\"generated\"' becomes '{item}.icon: \"generated\"'.",
    )
    ap.add_argument(
        "-H",
        "--docker-host",
        type=str,
        default=getenv("DOCKER_HOST"),
        help="The address of the docker host, for example ssh://user@host. Defaults to local socket.",
    )
    ap.add_argument(
        "--debounce",
        type=int,
        default=getenv("DEBOUNCE_SECONDS", 60),
        help="If using daemon, only regenerate config after this many seconds without new events. Defaults to 60.",
    )
    ap.add_argument("--loglevel", default=getenv("LOGLEVEL", "warning"))

    args = ap.parse_args()

    logger.setLevel(args.loglevel.upper())

    if not args.output_dir.is_dir():
        logger.error(f"Output directory '{args.output_dir}' is not a directory.")
        exit(1)

    if args.default_domain is None:
        logger.warning("No default domain set, omitting containers without URL")

    try:
        client = (
            docker.DockerClient()
            if args.docker_host is None
            else docker.DockerClient(base_url=args.docker_host)
        )
        logger.info("Connected to docker")
    except Exception as e:
        logger.critical(f"Error connecting to docker: {str(e)}")
        exit(1)

    if args.mode == "build":
        build_config(client, args)
    elif args.mode == "daemon":
        daemon(client, args)

"""Argument parsing and execution shared by image-checking command lines."""

import argparse

from .checker import check_images
from .mirrors import load_rules
from .report import exit_code, print_summary, write_json


def parser():
    result = argparse.ArgumentParser(description="Check images in OpenShift mirror registries")
    result.add_argument("--idms", action="append", required=True, metavar="FILE",
                        help="IDMS, ITMS, or ICSP manifest (repeatable)")
    result.add_argument("--authfile")
    result.add_argument("--check-blobs", action="store_true",
                        help="HEAD-check config and layer blobs without downloading them")
    result.add_argument("--ca-file", metavar="FILE",
                        help="additional CA bundle for blob checks")
    result.add_argument("--arch", default="amd64")
    result.add_argument("--os", dest="os_", default="linux")
    result.add_argument("--workers", type=int, default=8)
    result.add_argument("--timeout", type=int, default=60)
    result.add_argument("--skopeo", default="skopeo")
    result.add_argument("--json", metavar="FILE")
    result.add_argument("--insecure-host", action="append", default=[], metavar="HOST")
    inputs = result.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--image", action="append", nargs="+", metavar="REF")
    inputs.add_argument("--images-file", metavar="FILE")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    if args.image:
        images = [item for group in args.image for item in group]
    else:
        with open(args.images_file, "r", encoding="utf-8") as stream:
            images = [line.strip() for line in stream if line.strip() and not line.lstrip().startswith("#")]
    rules = load_rules(args.idms)
    results = check_images(images, rules, authfile=args.authfile, arch=args.arch,
                           os_=args.os_, workers=args.workers,
                           insecure_hosts=args.insecure_host, timeout=args.timeout,
                           skopeo=args.skopeo, check_blobs=args.check_blobs,
                           ca_file=args.ca_file)
    print_summary(results)
    if args.json:
        write_json(args.json, results)
    return exit_code(results)

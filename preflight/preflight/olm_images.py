"""Collect bundle and related images, retaining their owning upgrade hops."""

from dataclasses import dataclass, field


@dataclass
class ImageSet:
    images: list = field(default_factory=list)
    hops_by_image: dict = field(default_factory=dict)
    required_packages: list = field(default_factory=list)
    required_gvks: list = field(default_factory=list)


def collect_images(path, catalog_image=None):
    result = ImageSet()

    def add_image(image, hop):
        if not image:
            return
        if image not in result.hops_by_image:
            result.images.append(image)
            result.hops_by_image[image] = []
        if hop not in result.hops_by_image[image]:
            result.hops_by_image[image].append(hop)

    if catalog_image:
        add_image(catalog_image, "catalog")
    packages, gvks = set(), set()
    for bundle in path:
        add_image(bundle.image, bundle.name)
        for image in bundle.related_images:
            add_image(image, bundle.name)
        for package, version_range in bundle.required_packages:
            key = (package, version_range)
            if key not in packages:
                packages.add(key)
                result.required_packages.append({"package": package, "range": version_range,
                                                 "required_by": [bundle.name]})
            else:
                owners = next(item for item in result.required_packages
                              if (item["package"], item["range"]) == key)["required_by"]
                if bundle.name not in owners:
                    owners.append(bundle.name)
        for gvk in bundle.required_gvks:
            if gvk not in gvks:
                gvks.add(gvk)
                result.required_gvks.append({"group": gvk[0], "version": gvk[1], "kind": gvk[2],
                                             "required_by": [bundle.name]})
            else:
                owners = next(item for item in result.required_gvks
                              if (item["group"], item["version"], item["kind"]) == gvk)[
                                  "required_by"]
                if bundle.name not in owners:
                    owners.append(bundle.name)
    return result

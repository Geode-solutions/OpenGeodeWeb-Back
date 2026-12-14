"""Build the Wire and Well test files. Run from tests/data."""

import opengeode as og
import opengeode_geosciences as og_geosciences

TRAJECTORY = [(0, 0, 0), (0, 0, -100), (10, 0, -200), (20, 0, -300)]
POSITION_3D = "position_3D"


def make_wire() -> og.Wire:
    curve = og.EdgedCurve3D.create()
    builder = og.EdgedCurveBuilder3D.create(curve)
    for point in TRAJECTORY:
        builder.create_point(og.Point3D(list(point)))
    for vertex in range(len(TRAJECTORY) - 1):
        builder.create_edge_with_vertices(vertex, vertex + 1)
    return og.convert_curve_into_wire(curve, list(range(1, len(TRAJECTORY) - 1)))


def make_well(wire: og.Wire) -> og_geosciences.Well:
    well = og_geosciences.Well(wire)
    builder = og_geosciences.WellBuilder(well)
    horizon = well.horizon(builder.add_horizon())
    for corner in well.corners():
        if len(list(well.incident_lines(corner))) == 2:
            builder.add_corner_in_horizon(corner, horizon)
    unit = well.stratigraphic_unit(builder.add_stratigraphic_unit())
    for line in well.lines():
        builder.add_line_in_stratigraphic_unit(line, unit)
    return well


def delete_position_3d(well: og_geosciences.Well) -> None:
    builder = og_geosciences.WellBuilder(well)
    for corner in well.corners():
        builder.corner_mesh_builder(
            corner
        ).coordinate_reference_system_manager_builder3D().delete_coordinate_reference_system(
            POSITION_3D
        )
    for line in well.lines():
        builder.line_mesh_builder(
            line
        ).coordinate_reference_system_manager_builder3D().delete_coordinate_reference_system(
            POSITION_3D
        )


def main() -> None:
    wire = make_wire()
    og.save_wire(wire, "test.og_wire")
    well = make_well(wire)
    og_geosciences.save_well(well, "test.og_well")
    delete_position_3d(well)
    og_geosciences.save_well(well, "well_no_3d.og_well")


if __name__ == "__main__":
    main()

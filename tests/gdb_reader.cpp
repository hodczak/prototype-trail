// Reads a layer of a file geodatabase with Esri's File Geodatabase API, for `test_writers.py`
//
//     gdb_reader <geodatabase> <layer>
//
// Prints the number of rows, then keeps the geodatabase open until standard input ends

#include <FileGDBAPI.h>

#include <iostream>
#include <string>

using namespace FileGDBAPI;

int main(int argc, char** argv) {
    if (argc != 3) return 2;
    const std::string path = argv[1];
    const std::string layer = argv[2];
    // the API takes wide strings. Both arguments are ASCII
    const std::wstring wide_path(path.begin(), path.end());
    const std::wstring wide_layer(layer.begin(), layer.end());

    Geodatabase geodatabase;
    if (OpenGeodatabase(wide_path, geodatabase) != S_OK) return 3;
    Table table;
    if (geodatabase.OpenTable(L"\\" + wide_layer, table) != S_OK) return 4;
    EnumRows rows;
    if (table.Search(L"*", L"", true, rows) != S_OK) return 5;
    Row row;
    int count = 0;
    while (rows.Next(row) == S_OK) ++count;
    std::cout << count << std::endl;

    std::cin.get();
    rows.Close();
    geodatabase.CloseTable(table);
    return CloseGeodatabase(geodatabase) == S_OK ? 0 : 6;
}

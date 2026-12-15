from utils import run_command,get_solc_executable
from ast_walker import AstWalker
import json

class AstHelper:
    def __init__(self, filename, input_type, solc_select, solidity_version=""):
        self.filename = filename
        self.input_type = input_type
        self.solc_version = solidity_version
        self.solc_select = solc_select
        if input_type == "solidity":
            self.source_list = self.get_source_list(filename)
        elif input_type == "standard json":
            self.source_list = self.get_source_list_standard_json(filename)
        else:
            raise Exception("There is no such type of input")
        self.contracts = self.extract_contract_definitions(self.source_list)


    def __str__(self):
        return "AstHelper: "+self.filename

    def __repr__(self):
        return str(self)

        
    def get_source_list_standard_json(self, filename):
        with open('standard_json_output', 'r') as f:
            out = f.read()
        out = json.loads(out)
        return out["sources"]

    def get_source_list(self, filename):
        
        if self.solc_select:
            solc = "solc"
        else:
            solc = get_solc_executable(self.solc_version)


        cmd = solc+" --combined-json ast %s" % filename
            
        out = run_command(cmd)
        out = json.loads(out)
        return out["sources"]

    def extract_contract_definitions(self, sourcesList):
        ret = {
            "contractsById": {},
            "contractsByName": {},
            "sourcesByContract": {}
        }
        walker = AstWalker()
        for k in sourcesList:
            if self.input_type == "solidity":
                ast = sourcesList[k]["AST"]
            else:
                # legacyAST only exists before solc 0.8.0, from then on it is ast
                ast = sourcesList[k].get("legacyAST", sourcesList[k].get("ast"))
            nodes = []
            walker.walk(ast, {"name": "ContractDefinition"}, nodes)
            for node in nodes:
                ret["contractsById"][node["id"]] = node
                ret["sourcesByContract"][node["id"]] = k
                ret["contractsByName"][k + ':' + node["attributes"]["name"]] = node
        return ret

    def get_linearized_base_contracts(self, id, contractsById):
        return map(lambda id: contractsById[id], contractsById[id]["attributes"]["linearizedBaseContracts"])

    def extract_state_definitions(self, c_name):
        node = self.contracts["contractsByName"][c_name]
        state_vars = []
        if node:
            base_contracts = self.get_linearized_base_contracts(node["id"], self.contracts["contractsById"])
            base_contracts = list(base_contracts)
            base_contracts = list(reversed(base_contracts))
            for contract in base_contracts:
                if "children" in contract:
                    for item in contract["children"]:
                        if item["name"] == "VariableDeclaration":
                            state_vars.append(item)
        return state_vars

    def extract_states_definitions(self):
        ret = {}
        for contract in self.contracts["contractsById"]:
            name = self.contracts["contractsById"][contract]["attributes"]["name"]
            source = self.contracts["sourcesByContract"][contract]
            full_name = source + ":" + name
            ret[full_name] = self.extract_state_definitions(full_name)
        return ret

    def extract_func_call_definitions(self, c_name):
        node = self.contracts["contractsByName"][c_name]
        walker = AstWalker()
        nodes = []
        if node:
            walker.walk(node, {"name":  "FunctionCall"}, nodes)
        return nodes

    def extract_func_calls_definitions(self):
        ret = {}
        for contract in self.contracts["contractsById"]:
            name = self.contracts["contractsById"][contract]["attributes"]["name"]
            source = self.contracts["sourcesByContract"][contract]
            full_name = source + ":" + name
            ret[full_name] = self.extract_func_call_definitions(full_name)
        return ret


    #Modified by PG
    #It does not return constant state variables
    def extract_state_variable_names(self, c_name):
        
        state_variables = self.extract_states_definitions().get(c_name,[])
        var_names = []
        for var_name in state_variables:
            
            if not var_name["attributes"]["constant"]:
                var_names.append(var_name["attributes"]["name"])
 
        return var_names

    def extract_constant_state_variable_names(self, c_name):
        state_variables = self.extract_states_definitions()[c_name]
        var_names = []
        for var_name in state_variables:
            
            if var_name["attributes"]["constant"]:
                var_names.append(var_name["attributes"]["name"])
 
        return var_names

    def extract_func_call_srcs(self, c_name):
        func_calls = self.extract_func_calls_definitions()[c_name]
        func_call_srcs = []
        for func_call in func_calls:
            func_call_srcs.append(func_call["src"])
        return func_call_srcs

    def get_callee_src_pairs(self, c_name):
        node = self.contracts["contractsByName"][c_name]
        walker = AstWalker()
        nodes = []
        if node:
            list_of_attributes = [
                {"attributes": {"member_name": "delegatecall"}},
                {"attributes": {"member_name": "call"}},
                {"attributes": {"member_name": "callcode"}}
            ]
            walker.walk(node, list_of_attributes, nodes)

        callee_src_pairs = []
        for node in nodes:
            if "children" in node and node["children"]:
                type_of_first_child = node["children"][0]["attributes"]["type"]
                if type_of_first_child.split(" ")[0] == "contract":
                    contract = type_of_first_child.split(" ")[1]
                    contract_path = self._find_contract_path(self.contracts["contractsByName"].keys(), contract)
                    callee_src_pairs.append((contract_path, node["src"]))
        return callee_src_pairs

    def _find_contract_path(self, contract_paths, contract):
        for path in contract_paths:
            cname = path.split(":")[-1]
            if contract == cname:
                return path
        return ""


    #Added by PG
    #It does not return constant state variables
    def extract_type_state_variable(self, c_name,state_var):
        state_variables = self.extract_states_definitions()[c_name]
        for var_name in state_variables:
            
            if var_name["attributes"]["name"]== state_var:
                return var_name["attributes"]["type"]


    def extract_type_state_variables(self, c_name):
        vars_map = {}
        state_variables = self.extract_states_definitions()[c_name]
        for var_name in state_variables:
            name = var_name["attributes"]["name"]
            vars_map[name] = var_name["attributes"]["type"] 
        return vars_map
 

    

    # ------------------------------------------------------------------
    # solc >= 0.8: the legacy AST ("name", "attributes", "children") is not
    # generated any more. The compact AST has "nodeType" and the attributes
    # directly in each node. The following methods return the same results as
    # the legacy ones above, and SourceMap calls one or the other depending on
    # the version of the compiler.
    # ------------------------------------------------------------------

    @staticmethod
    def _walk_v8(node, node_type, found):
        if isinstance(node, dict):
            if node.get("nodeType") == node_type:
                found.append(node)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    AstHelper._walk_v8(value, node_type, found)
        elif isinstance(node, list):
            for value in node:
                AstHelper._walk_v8(value, node_type, found)

    def _contracts_v8(self):
        if getattr(self, "_contracts_v8_cache", None) is None:
            by_id, by_name = {}, {}
            for k in self.source_list:
                ast = self.source_list[k].get("AST", self.source_list[k].get("ast"))
                nodes = []
                AstHelper._walk_v8(ast, "ContractDefinition", nodes)
                for node in nodes:
                    by_id[node["id"]] = node
                    by_name[k + ":" + node["name"]] = node
            self._contracts_v8_cache = (by_id, by_name)
        return self._contracts_v8_cache

    def extract_state_definitions_v8(self, c_name):
        by_id, by_name = self._contracts_v8()
        node = by_name.get(c_name)
        state_vars = []
        if node:
            for cid in reversed(node.get("linearizedBaseContracts", [])):
                for item in by_id.get(cid, {}).get("nodes", []):
                    if item.get("nodeType") == "VariableDeclaration" and item.get("stateVariable", False):
                        state_vars.append(item)
        return state_vars

    def extract_state_variable_names_v8(self, c_name):
        return [v["name"] for v in self.extract_state_definitions_v8(c_name) if not v.get("constant", False)]

    def extract_type_state_variable_v8(self, c_name, state_var):
        for v in self.extract_state_definitions_v8(c_name):
            if v["name"] == state_var:
                return v.get("typeDescriptions", {}).get("typeString")

    def extract_type_state_variables_v8(self, c_name):
        return {v["name"]: v.get("typeDescriptions", {}).get("typeString")
                for v in self.extract_state_definitions_v8(c_name)}

    def extract_func_call_srcs_v8(self, c_name):
        _, by_name = self._contracts_v8()
        node = by_name.get(c_name)
        nodes = []
        if node:
            AstHelper._walk_v8(node, "FunctionCall", nodes)
        return [n["src"] for n in nodes]

    def get_callee_src_pairs_v8(self, c_name):
        _, by_name = self._contracts_v8()
        node = by_name.get(c_name)
        nodes = []
        if node:
            AstHelper._walk_v8(node, "MemberAccess", nodes)
        callee_src_pairs = []
        for n in nodes:
            if n.get("memberName") in ("delegatecall", "call", "callcode"):
                type_of_expr = n.get("expression", {}).get("typeDescriptions", {}).get("typeString", "") or ""
                if type_of_expr.split(" ")[0] == "contract":
                    contract = type_of_expr.split(" ")[1]
                    contract_path = self._find_contract_path(by_name.keys(), contract)
                    callee_src_pairs.append((contract_path, n["src"]))
        return callee_src_pairs

// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Attestation, ReviewResolver} from "../src/ReviewResolver.sol";

/// @dev Stands in for EAS: the only caller the resolver listens to.
contract MockEAS {
    function attest(ReviewResolver r, Attestation calldata a) external payable returns (bool) {
        return r.attest{value: msg.value}(a);
    }

    function multiAttest(ReviewResolver r, Attestation[] calldata list, uint256[] calldata values) external returns (bool) {
        return r.multiAttest(list, values);
    }

    function revoke(ReviewResolver r, Attestation calldata a) external returns (bool) {
        return r.revoke(a);
    }

    function multiRevoke(ReviewResolver r, Attestation[] calldata list, uint256[] calldata values) external returns (bool) {
        return r.multiRevoke(list, values);
    }
}

/// @dev Anyone who is neither EAS nor the owner.
contract Stranger {
    function attest(ReviewResolver r, Attestation calldata a) external returns (bool) {
        return r.attest(a);
    }

    function setAttester(ReviewResolver r, address who) external {
        r.setAttester(who, true);
    }

    function accept(ReviewResolver r) external {
        r.acceptOwnership();
    }
}

/// Each test is a way someone would try to get a review onto the chain that should not be there.
contract ReviewResolverTest {
    MockEAS eas;
    ReviewResolver res;
    Stranger stranger;
    address constant ATTESTER = address(0xA77E57E4);
    address constant SELLER = address(0x5E11E4);
    address constant PAYER = address(0xB0B);
    bytes32 constant REF = keccak256("flow-1");
    bytes32 constant PAYMENT_TX = keccak256("settlement tx");

    function setUp() public {
        eas = new MockEAS();
        res = new ReviewResolver(address(eas), address(this), ATTESTER);
        stranger = new Stranger();
    }

    function _att(bytes32 ref, address seller, address payer, uint8 score, address attester)
        internal
        view
        returns (Attestation memory a)
    {
        a.uid = keccak256(abi.encode(ref, score, attester));
        a.schema = res.schemaUid();
        a.recipient = seller;
        a.attester = attester;
        a.revocable = true;
        a.data = abi.encode(ref, PAYMENT_TX, uint64(11155111), seller, payer, uint64(1_000_000), score, keccak256("good work"));
    }

    function _good() internal view returns (Attestation memory) {
        return _att(REF, SELLER, PAYER, 4, ATTESTER);
    }

    function _rejected(Attestation memory a) internal returns (bool) {
        try eas.attest(res, a) returns (bool) {
            return false;
        } catch {
            return true;
        }
    }

    function testRecordsAReviewFromTheRegisteredAttester() public {
        Attestation memory a = _good();
        require(eas.attest(res, a), "attest");
        require(res.reviewOf(REF) == a.uid, "uid stored");
        require(res.reviewCount(SELLER) == 1 && res.scoreSum(SELLER) == 4, "counts");
        require(res.averageTimes100(SELLER) == 400, "average");
        require(!res.isPayable(), "not payable");
    }

    function testOnlyEasMayCallTheResolver() public {
        Attestation memory a = _good();
        try stranger.attest(res, a) returns (bool) {
            revert("a direct call was accepted");
        } catch {}
        try res.attest(a) returns (bool) {
            revert("the owner calling directly was accepted");
        } catch {}
        require(res.reviewCount(SELLER) == 0, "nothing recorded");
    }

    function testUnregisteredAttesterIsRejected() public {
        require(_rejected(_att(REF, SELLER, PAYER, 5, address(stranger))), "unknown attester");
        require(_rejected(_att(REF, SELLER, PAYER, 5, SELLER)), "seller attesting for itself");
    }

    function testOnePaymentOneReview() public {
        require(eas.attest(res, _good()), "first");
        require(_rejected(_att(REF, SELLER, PAYER, 5, ATTESTER)), "second review of the same payment");
        require(res.reviewCount(SELLER) == 1 && res.scoreSum(SELLER) == 4, "unchanged");
    }

    function testScoreMustBeOneToFive() public {
        require(_rejected(_att(REF, SELLER, PAYER, 0, ATTESTER)), "score 0");
        require(_rejected(_att(REF, SELLER, PAYER, 6, ATTESTER)), "score 6");
        require(_rejected(_att(REF, SELLER, PAYER, 255, ATTESTER)), "score 255");
    }

    function testSellerCannotBeItsOwnPayer() public {
        require(_rejected(_att(REF, SELLER, SELLER, 5, ATTESTER)), "self review");
    }

    function testRecipientMustBeTheSeller() public {
        Attestation memory a = _good();
        a.recipient = PAYER; // praise credited to someone other than the seller in the data
        require(_rejected(a), "recipient mismatch");
    }

    function testMalformedDataIsRejected() public {
        Attestation memory a = _good();
        a.data = abi.encode(REF, PAYMENT_TX, uint64(1), SELLER, PAYER, uint64(1), uint8(5), keccak256("x"), uint256(1)); // an extra field
        require(_rejected(a), "extra field");
        a.data = hex"";
        require(_rejected(a), "empty data");
        a = _att(bytes32(0), SELLER, PAYER, 5, ATTESTER);
        require(_rejected(a), "no payment reference");
        // a score that does not fit uint8, written straight into the encoded bytes
        a = _good();
        a.data = abi.encode(REF, PAYMENT_TX, uint64(1), SELLER, PAYER, uint64(1), uint256(261), keccak256("x")); // 261 = 0x105, low byte 5
        require(_rejected(a), "score with dirty high bits");
    }

    function testReviewMustPointAtARealPayment() public {
        Attestation memory a = _good();
        a.data = abi.encode(REF, bytes32(0), uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(5), keccak256("x"));
        require(_rejected(a), "no settlement transaction");
        a.data = abi.encode(REF, PAYMENT_TX, uint64(0), SELLER, PAYER, uint64(1_000_000), uint8(5), keccak256("x"));
        require(_rejected(a), "no settlement chain");
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(0), uint8(5), keccak256("x"));
        require(_rejected(a), "a payment of nothing");
    }

    function testNoEtherIsAccepted() public {
        Attestation memory a = _good();
        try eas.attest{value: 1}(res, a) returns (bool) {
            revert("value was accepted");
        } catch {}
        (bool sent,) = address(res).call{value: 1}("");
        require(!sent, "plain transfer was accepted");
    }

    function testRevokeRemovesTheScoreButThePaymentStaysUsed() public {
        Attestation memory a = _good();
        require(eas.attest(res, a), "attest");
        require(eas.revoke(res, a), "revoke");
        require(res.reviewCount(SELLER) == 0 && res.scoreSum(SELLER) == 0, "counts back to zero");
        require(res.reviewOf(REF) == res.REVOKED(), "marked revoked");
        require(_rejected(_att(REF, SELLER, PAYER, 5, ATTESTER)), "payment reviewed again after a revoke");
        // a second review of the seller stands; revoking the first one again must not take it down
        require(eas.attest(res, _att(keccak256("flow-9"), SELLER, address(0xCA401), 5, ATTESTER)), "other review");
        try eas.revoke(res, a) returns (bool) {
            revert("revoked twice");
        } catch {}
        require(res.reviewCount(SELLER) == 1 && res.scoreSum(SELLER) == 5, "the other review is untouched");
        Attestation memory unknown = _att(keccak256("flow-2"), SELLER, PAYER, 3, ATTESTER);
        try eas.revoke(res, unknown) returns (bool) {
            revert("revoked a review that was never recorded");
        } catch {}
    }

    function testBatchWithARepeatedPaymentIsRejectedWhole() public {
        Attestation[] memory list = new Attestation[](2);
        uint256[] memory values = new uint256[](2);
        list[0] = _good();
        list[1] = _att(REF, SELLER, PAYER, 5, ATTESTER);
        try eas.multiAttest(res, list, values) returns (bool) {
            revert("batch with a duplicate was accepted");
        } catch {}
        require(res.reviewCount(SELLER) == 0, "nothing from the batch stands");
        list[1] = _att(keccak256("flow-2"), SELLER, address(0xCA401), 2, ATTESTER);
        require(eas.multiAttest(res, list, values), "honest batch");
        require(res.reviewCount(SELLER) == 2 && res.averageTimes100(SELLER) == 300, "two reviews, average 3.00");
    }

    function testOnlyThisResolversOwnSchemaCounts() public {
        require(res.schemaUid() == keccak256(abi.encodePacked(res.SCHEMA(), address(res), true)), "uid formula");
        Attestation memory a = _good();
        a.schema = keccak256(abi.encodePacked(res.SCHEMA(), address(res), false)); // same fields, not revocable
        require(_rejected(a), "another schema pointing at this resolver");
        a.schema = bytes32(0);
        require(_rejected(a), "no schema");
    }

    function testReviewsDoNotExpireAndCanAlwaysBeWithdrawn() public {
        Attestation memory a = _good();
        a.expirationTime = uint64(block.timestamp + 1 days);
        require(_rejected(a), "expiring review");
        a = _good();
        a.revocable = false;
        require(_rejected(a), "review that cannot be revoked");
    }

    function testRemovedAttesterCanNoLongerRevokeAndBatchRevokeCounts() public {
        Attestation[] memory list = new Attestation[](2);
        uint256[] memory values = new uint256[](2);
        list[0] = _good();
        list[1] = _att(keccak256("flow-2"), SELLER, address(0xCA401), 2, ATTESTER);
        require(eas.multiAttest(res, list, values), "two reviews");
        res.setAttester(ATTESTER, false); // a leaked key is removed: it must not be able to wipe the reviews it wrote
        try eas.multiRevoke(res, list, values) returns (bool) {
            revert("a removed attester revoked reviews");
        } catch {}
        try eas.revoke(res, list[0]) returns (bool) {
            revert("a removed attester revoked a review");
        } catch {}
        require(res.reviewCount(SELLER) == 2 && res.scoreSum(SELLER) == 6, "both still stand");
        res.setAttester(ATTESTER, true); // the operator, as a registered attester, can still withdraw them
        require(eas.multiRevoke(res, list, values), "batch revoke");
        require(res.reviewCount(SELLER) == 0 && res.scoreSum(SELLER) == 0, "both removed");
        try eas.multiRevoke(res, list, values) returns (bool) {
            revert("batch revoked twice");
        } catch {}
    }

    function testOnlyTheOwnerManagesAttesters() public {
        try stranger.setAttester(res, address(stranger)) {
            revert("a stranger registered an attester");
        } catch {}
        res.setAttester(ATTESTER, false);
        require(_rejected(_good()), "removed attester still accepted");
        res.setAttester(address(0xBEEF), true);
        require(eas.attest(res, _att(REF, SELLER, PAYER, 4, address(0xBEEF))), "new attester");
    }

    function testOwnershipMovesInTwoSteps() public {
        try stranger.accept(res) {
            revert("ownership taken without an offer");
        } catch {}
        res.transferOwnership(address(0xDEAD)); // a wrong address offered first can simply be replaced
        res.transferOwnership(address(stranger));
        require(res.owner() == address(this), "still the old owner until accepted");
        stranger.accept(res);
        require(res.owner() == address(stranger), "new owner");
        try res.setAttester(address(0xBEEF), true) {
            revert("old owner still in control");
        } catch {}
    }
}
